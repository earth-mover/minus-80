#!/usr/bin/env bash
# Run 2: name the image catalog at the store's root, then publish the store's
# index as the Iceberg table chammi-75-tables.images in earthmover-biology,
# from main of earthmover-biology/chammi-75. Runs from a laptop: it reads
# index/ and cells/ from Arraylake and writes about two million rows.
#
# Ran 2026-12-01, 19:41 to 19:42 UTC, from commit 1cb2518. The root's tables
# attribute was committed to main as KZD7DCMA3FZ1STMWEWYG, and 2,065,604 rows
# of 41 columns describing that snapshot were written and read back.
set -euo pipefail
: "${ARRAYLAKE_TOKEN:?set ARRAYLAKE_TOKEN to a token with write on the repo and the namespace}"
ROOT=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
if [[ -n $(git -C "$ROOT" status --porcelain -- src ingests/chammi-75 pyproject.toml uv.lock) ]]; then
    echo "uncommitted changes under src/, ingests/chammi-75/ or the lockfile; commit them first" >&2
    exit 1
fi
echo "commit $(git -C "$ROOT" rev-parse HEAD)"
cd "$ROOT/ingests/chammi-75"
uv run --package chammi-75-ingest python tables.py \
    --repo arraylake://earthmover-biology/chammi-75 --branch main
