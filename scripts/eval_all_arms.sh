#!/usr/bin/env bash
# Score every five-arm prediction file with the official harness.
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 1

for arm in base iterative greedy fides_single_line fides_full_archive; do
    predictions="artifacts/predictions/deepseek-v3-arms/$arm.jsonl"
    digest=$(sha256sum "$predictions" | cut -c1-8)
    echo "=== $arm $digest ==="
    .venv-linux/bin/python scripts/eval_predictions.py \
        --dataset data/SWE-bench_Verified.jsonl \
        --predictions "$predictions" \
        --run-id "arms-$arm-$digest" \
        --workers 2 --timeout 900 2>&1 | tail -8
done
