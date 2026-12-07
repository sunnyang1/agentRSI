#!/usr/bin/env bash
# Official-score one predictions file. Args: <predictions-relative-path> <run-id>
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 1
.venv-linux/bin/python scripts/eval_predictions.py \
    --dataset data/SWE-bench_Verified.jsonl \
    --predictions "$1" \
    --run-id "$2" \
    --workers 2 --timeout 900
