#!/usr/bin/env bash
# Pre-M3 smoke: one search-arm task with the official sandbox feedback path.
# Not part of M3 (separate dirs, not counted).
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 1
: "${DEEPSEEK_API_KEY:?DEEPSEEK_API_KEY is not set}"
mkdir -p artifacts/m3-smoke artifacts/predictions/m3-smoke
.venv-linux/bin/python experiments/exp_fides_realfix_run.py run \
    --manifest experiments/realfix_30_manifest.json \
    --plan experiments/realfix_30_plan_v3_recommended.json \
    --arm greedy \
    --instance-id sympy__sympy-13798 \
    --base-url https://api.deepseek.com/v1 \
    --api-key-env DEEPSEEK_API_KEY \
    --max-output-tokens 65536 \
    --reasoning-effort high \
    --model-timeout 300 \
    --repository-cache artifacts/repositories \
    --predictions artifacts/predictions/m3-smoke/greedy.jsonl \
    --work-dir artifacts/m3-smoke/work \
    --sandbox-command bash scripts/m3_sandbox.sh \
        --dataset data/SWE-bench_Verified.jsonl \
        --model-name deepseek-flash \
        --work-root artifacts/m3-smoke/sandbox \
        --timeout 1800
