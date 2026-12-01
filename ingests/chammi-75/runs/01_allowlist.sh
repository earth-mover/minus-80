#!/usr/bin/env bash
# Run 1: every allowlisted study (59: CC BY 4.0, CC0 1.0 and CC BY-SA), one VM in
# us-west-2, into the branch ingest of earthmover-biology/chammi-75.
#
# Ran 2026-12-01, 18:57 to 19:41 UTC, from commit 458de60, as Coiled job
# chammi-all-185551. The 59 studies were written by 19:14; the merge, index,
# cells and commit took until 19:25:45, snapshot F6KBCK9EVWCR8T68TPYG on
# ingest (2,065,604 images in 1,042 stacks). verify.py passed licenses,
# complete and the seven OME-Zarr gates by 19:26:30, then its pixel check
# read nothing until the job's 15-minute limit stopped it (exit 124). One
# chunk read through the store from a laptop afterwards matched in 1.0 s.
# main was fast-forwarded to ingest.
#
# Two earlier attempts, from 2fac9a0 and 3bcca1a, were stopped when S3
# answered 503 SlowDown to PNG header reads and a study failed; 458de60 made
# the archive store retry patiently and halved the header reads in flight.
set -euo pipefail
bash "$(dirname "$0")/../coiled/launch.sh" ingest
