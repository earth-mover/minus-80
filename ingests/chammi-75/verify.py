"""Check a finished CHAMMI-75 store against the source, in about a minute.

The ingest's tests check every plane, every cell and the OME-Zarr metadata of
a fixture built with the bucket's layout. Two things depend on the real
archive and can only be checked on the finished store:

  licenses  Every study in the store is allowlisted and states its license;
            index/ holds no row of any other study. The store is shared
            with others, and a row of a non-commercial study would break
            that study's terms.
  complete  Each study holds every image and PNG the metadata lists for it,
            read from the work directory's local copy of the metadata. A
            study that lost images would otherwise go unnoticed.

    uv run --package chammi-75-ingest python ingests/chammi-75/verify.py \\
        --repo <icechunk dir or arraylake://org/repo> [--work <dir>]
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import duckdb
import pandas as pd
import zarr

from minus80.core.fetch import cache_dir
from minus80.core.icechunk_io import ARRAYLAKE, arraylake_repository, open_repository

import pipeline
from ingest import INDEX_COLUMNS, LICENSES, ROOT

CHECKS = ["licenses", "complete"]


def open_store(location: str, branch: str):
    repo = arraylake_repository(location) if location.startswith(ARRAYLAKE) else open_repository(location)
    return zarr.open_group(repo.readonly_session(branch).store, mode="r")


def load_index(root) -> pd.DataFrame:
    return pd.DataFrame({k: root[f"index/{k}"][:] for k in INDEX_COLUMNS})


def check_licenses(root, index: pd.DataFrame) -> list[str]:
    problems = []
    studies = sorted(set(root.group_keys()) - {"OME", "index", "cells"})
    for study in studies:
        stated = dict(root[study].attrs).get("annotations", {}).get("license")
        if study not in LICENSES:
            problems.append(f"{study}: in the store but not allowlisted")
        elif stated != LICENSES[study]:
            problems.append(f"{study}: states license {stated!r}, the allowlist says {LICENSES[study]!r}")
    if dict(root.attrs).get("licenses") != ROOT["licenses"]:
        problems.append("the root's license table differs from the allowlist")
    if leaked := sorted(set(index["study"]) - LICENSES.keys()):
        problems.append(f"index/ holds rows of studies that are not allowlisted: {leaked}")
    wrong = index["license"] != index["study"].map(LICENSES)
    if wrong.any():
        problems.append(f"index/license disagrees with the allowlist on {int(wrong.sum()):,} rows")
    if sorted(index["study"].unique()) != studies:
        problems.append(f"index/ studies {sorted(index['study'].unique())} differ from the groups {studies}")
    print(f"  {len(studies)} studies, {len(index):,} images", flush=True)
    return problems


def check_complete(root, index: pd.DataFrame, metadata: Path) -> list[str]:
    """Each study's images and PNGs against the metadata; a trial store's sample against its first images."""
    studies = sorted(index["study"].unique())
    sample = dict(root.attrs).get("contents", {}).get("sample")
    keep = "" if sample is None else f"where rank <= {int(sample)}"
    listed = duckdb.sql(f"""
        with m as (
          select "experiment.study" study, "imaging.multi_channel_id" image,
                 dense_rank() over (partition by "experiment.study" order by "imaging.multi_channel_id") rank
          from read_parquet('{metadata}') where "experiment.study" in ({",".join(f"'{s}'" for s in studies)}))
        select study, count(distinct image) images, count(*) pngs from m {keep}
        group by 1""").df().set_index("study")
    problems = []
    for study in studies:
        rows = index[index["study"] == study]
        stacks = rows.drop_duplicates("stack")
        pngs = sum(root[f"{s}/ch{slot}/0"].shape[0] for s, channels in
                   stacks[["stack", "channels"]].itertuples(index=False) for slot in channels.split("-"))
        expected = listed.loc[study]
        if len(rows) != expected["images"] or pngs != expected["pngs"]:
            problems.append(f"{study}: {len(rows):,} images and {pngs:,} PNGs stored, the metadata "
                            f"lists {expected['images']:,} and {expected['pngs']:,}")
    print(f"  {int(listed['pngs'].sum()):,} PNGs listed for {len(studies)} studies", flush=True)
    return problems


def verify(location: str, branch: str, work: Path, checks: list[str]) -> dict[str, list[str]]:
    root = open_store(location, branch)
    index = load_index(root)
    metadata = work / f"{Path(pipeline.METADATA_CSV).stem}.parquet"
    failures = {}
    for check in checks:
        started = time.monotonic()
        print(check, flush=True)
        if check == "licenses":
            problems = check_licenses(root, index)
        elif check == "complete":
            problems = check_complete(root, index, metadata)
        else:
            raise ValueError(f"unknown check {check}")
        print(f"  {'FAIL' if problems else 'pass'} {check} in {time.monotonic() - started:.1f} s", flush=True)
        for problem in problems[:10]:
            print(f"    {problem}", flush=True)
        failures[check] = problems
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--work", type=Path, default=Path(cache_dir()) / "chammi-75",
                        help="the ingest's work directory, holding the metadata's Parquet copy")
    parser.add_argument("--checks", default=",".join(CHECKS), help=f"comma-separated, from {CHECKS}")
    args = parser.parse_args(argv)
    failures = verify(args.repo, args.branch, args.work, args.checks.split(","))
    failed = [k for k, v in failures.items() if v]
    print("all checks pass" if not failed else f"failed: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
