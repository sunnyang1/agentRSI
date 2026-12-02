#!/usr/bin/env bash
# Run the RealFix dev arms inside WSL (native Docker; no wsl.exe indirection).
# Requires DEEPSEEK_API_KEY in the environment (WSLENV is honored).
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 1
: "${DEEPSEEK_API_KEY:?DEEPSEEK_API_KEY is not set}"

ARMS=(${ARMS:-iterative greedy fides_single_line fides_full_archive})
IDS=(${IDS:-sympy__sympy-13798 sphinx-doc__sphinx-9230 astropy__astropy-8707 pylint-dev__pylint-7080 matplotlib__matplotlib-25332 pytest-dev__pytest-7432})
PLAN="${PLAN:-experiments/realfix_30_plan_v3_think.json}"
PREDICTIONS_ROOT="${PREDICTIONS_ROOT:-artifacts/predictions/deepseek-v3-arms}"
WORK_ROOT="${WORK_ROOT:-artifacts/deepseek-v3-arms}"
SANDBOX_ROOT="${SANDBOX_ROOT:-artifacts/sandbox-dev}"

for arm in "${ARMS[@]}"; do
    echo "=== ARM $arm start $(date -Is) ==="
    CMD=(
        .venv-linux/bin/python experiments/exp_fides_realfix_run.py run
        --manifest experiments/realfix_30_manifest.json
        --plan "$PLAN"
        --arm "$arm"
    )
    for id in "${IDS[@]}"; do CMD+=(--instance-id "$id"); done
    CMD+=(
        --base-url https://api.deepseek.com
        --api-key-env DEEPSEEK_API_KEY
        --max-output-tokens 32768
        --reasoning-effort low
        --model-timeout 900
        --repository-cache artifacts/repositories
        --predictions "$PREDICTIONS_ROOT/$arm.jsonl"
        --work-dir "$WORK_ROOT"
        --sandbox-command .venv-linux/bin/python experiments/realfix_swebench_sandbox.py
            --dataset data/SWE-bench_Verified.jsonl
            --model-name deepseek-flash
            --work-root "$SANDBOX_ROOT/$arm"
            --timeout 1800
    )
    if "${CMD[@]}"; then
        echo "=== ARM $arm done $(date -Is) ==="
    else
        echo "=== ARM $arm FAILED $(date -Is) ==="
    fi
done
