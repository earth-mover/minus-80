"""Publish the store's image index as the Iceberg table ``chammi-75-tables.images``.

A reader looking for images by their annotations (a cell line, a stain, a
plate) should not have to open the repo and read 34 arrays to find them. The
table holds the same rows as the store's ``index/``, one per image, and says
where each image sits in the store:

- every column of ``index/``, as the store has it;
- ``index_row``: the image's position along ``index/`` and ``cells/``;
- ``arrays``: the channel images that hold its pixels,
  ``<stack>/ch<slot>/0``, one per slot in ``channels``, each read at ``row``;
- ``cells_start``, ``cells_end``: its slice of ``cells/position`` and
  ``cells/area``;
- ``background_x``, ``background_y``: ``cells/background``, null where no
  background entry was moved;
- ``snapshot``: the Icechunk snapshot the rows describe.

A reader filters the table, opens the repo at ``snapshot`` and reads the
arrays a row names, and gets what the row describes even after the store
moves on. The table holds no pixels and no file paths. It is partitioned by
``study``, and rebuilding it replaces every row in one Iceberg commit.

The store names the table in its root attribute ``tables``, so a reader who
opens the store finds the table. That attribute is committed first, and the
rows are read from the snapshot it makes, so the table describes the store
that points to it.

The rows come from the Arraylake repo, not from a local build, so the table
can only describe a committed snapshot. The namespace must already exist,
with the ingest token granted write on it: the token cannot create one.

    ARRAYLAKE_TOKEN=... uv run --package chammi-75-ingest python ingests/chammi-75/tables.py \\
        --repo arraylake://earthmover-biology/chammi-75 --branch ingest [--dry-run]
"""

from __future__ import annotations

import argparse
import time

import numpy as np
import pyarrow as pa
import zarr
from arraylake import Client

from ingest import INDEX_COLUMNS, NO_BACKGROUND
from pipeline import open_for_writing, say

NAMESPACE = "chammi-75-tables"
TABLE = f"{NAMESPACE}.images"

TABLE_ATTRIBUTE = {
    "images": {
        "table": TABLE,
        "description": (
            "One row per image: the columns of index/, the arrays holding the image's channels "
            "(read each at row), its slice of cells/ (cells_start to cells_end) and the snapshot "
            "the row describes. Filter the table, then open the repo at that snapshot."),
    },
}


def point_root_at_table(repo, branch: str, org: str) -> str:
    """Commit the root's ``tables`` attribute unless it is already there; the branch's snapshot."""
    attribute = {name: {**entry, "warehouse": org} for name, entry in TABLE_ATTRIBUTE.items()}
    session = repo.writable_session(branch)
    root = zarr.open_group(session.store, mode="a", zarr_format=3)
    if dict(root.attrs).get("tables") == attribute:
        return repo.lookup_branch(branch)
    root.attrs["tables"] = attribute
    return session.commit(f"Name the image catalog, the Iceberg table {TABLE}, at the root")


def index_rows(root: zarr.Group, snapshot: str) -> pa.Table:
    """The store's index as Arrow, one row per image, with where its data sits and the snapshot."""
    columns = {}
    for name in INDEX_COLUMNS:
        values = root[f"index/{name}"][:]
        if values.dtype.kind == "T":
            values = values.astype(object)
        elif values.dtype.kind == "u":
            # Iceberg has no unsigned integers.
            values = values.astype(np.int64)
        columns[name] = pa.array(values)
    n = len(columns["stack"])
    columns["index_row"] = pa.array(np.arange(n, dtype=np.int64))
    stacks, channels = columns["stack"].to_pylist(), columns["channels"].to_pylist()
    columns["arrays"] = pa.array(
        [[f"{stack}/ch{slot}/0" for slot in slots.split("-")] for stack, slots in zip(stacks, channels)],
        pa.list_(pa.string()))
    starts = root["cells/image_start"][:].astype(np.int64)
    if len(starts) != n + 1:
        raise ValueError(f"cells/image_start has {len(starts):,} entries for {n:,} index rows")
    columns["cells_start"], columns["cells_end"] = pa.array(starts[:-1]), pa.array(starts[1:])
    background = root["cells/background"][:]
    absent = (background == NO_BACKGROUND).all(axis=1)
    for k, name in enumerate(("background_x", "background_y")):
        columns[name] = pa.array(background[:, k].astype(np.int64), mask=absent)
    columns["snapshot"] = pa.array([snapshot] * n, pa.string())
    return pa.table(columns)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", required=True, help="arraylake://<org>/<repo>")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--dry-run", action="store_true",
                        help="build the rows from the branch's tip and print them; write nothing")
    args = parser.parse_args()
    org = args.repo.removeprefix("arraylake://").split("/")[0]

    repo = open_for_writing(args.repo, args.branch)
    if args.dry_run:
        snapshot = repo.lookup_branch(args.branch)
    else:
        snapshot = point_root_at_table(repo, args.branch, org)
        say(f"root names {TABLE}; rows describe snapshot {snapshot}")
    root = zarr.open_group(repo.readonly_session(snapshot_id=snapshot).store, mode="r")
    started = time.monotonic()
    rows = index_rows(root, snapshot)
    say(f"{rows.num_rows:,} rows, {rows.num_columns} columns in {time.monotonic() - started:.0f} s")
    if args.dry_run:
        print(rows.schema)
        print(rows.slice(0, 3).to_pandas().T)
        return

    catalog = Client().get_iceberg(org)
    if not catalog.namespace_exists(NAMESPACE):
        raise SystemExit(f"namespace {NAMESPACE} does not exist in {org}; create it in the web app")
    table = (catalog.load_table(TABLE) if catalog.table_exists(TABLE)
             else catalog.create_table(TABLE, schema=rows.schema))
    started = time.monotonic()
    with table.update_schema() as update:
        update.union_by_name(rows.schema)
    if not any(field.name == "study" for field in table.spec().fields):
        with table.update_spec() as spec:
            spec.add_identity("study")
    with table.transaction() as transaction:
        transaction.delete("True")
        transaction.append(rows)
    say(f"wrote {TABLE} in {time.monotonic() - started:.0f} s")

    back = catalog.load_table(TABLE).scan(selected_fields=("image_id", "snapshot")).to_arrow()
    if back.num_rows != rows.num_rows:
        raise SystemExit(f"{back.num_rows:,} rows read back, {rows.num_rows:,} written")
    if set(back["snapshot"].to_pylist()) != {snapshot}:
        raise SystemExit("rows from another snapshot remain")
    if sorted(back["image_id"].to_pylist()) != sorted(rows["image_id"].to_pylist()):
        raise SystemExit("the image IDs read back differ from those written")
    say(f"read back {back.num_rows:,} rows, all at {snapshot}")


if __name__ == "__main__":
    main()
