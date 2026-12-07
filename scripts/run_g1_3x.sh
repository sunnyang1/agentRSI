#!/usr/bin/env bash
# Three independent G1 base runs at the recommended config, then official scoring.
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 1
: "${DEEPSEEK_API_KEY:?DEEPSEEK_API_KEY is not set}"

IDS=(
    sympy__sympy-13798
    sphinx-doc__sphinx-9230
    astropy__astropy-8707
    pylint-dev__pylint-7080
    matplotlib__matplotlib-25332
    pytest-dev__pytest-7432
)
ROOT=artifacts/g1-head-20261208
mkdir -p "$ROOT"

for run in 1 2 3; do
    run_dir="$ROOT/run$run"
    pred="$ROOT/run$run-base.jsonl"
    echo "=== RUN $run generation start $(date -Is) ==="
    CMD=(
        .venv-linux/bin/python experiments/exp_fides_realfix_run.py run
        --manifest experiments/realfix_30_manifest.json
        --plan experiments/realfix_30_plan_v3_recommended.json
        --arm base
        --base-url https://api.deepseek.com/v1
        --api-key-env DEEPSEEK_API_KEY
        --max-output-tokens 65536
        --reasoning-effort max
        --model-timeout 1800
        --repository-cache artifacts/repositories
        --predictions "$pred"
        --work-dir "$run_dir"
    )
    for id in "${IDS[@]}"; do CMD+=(--instance-id "$id"); done
    if ! "${CMD[@]}"; then
        echo "=== RUN $run generation FAILED $(date -Is) ==="
        continue
    fi
    digest=$(sha256sum "$pred" | cut -c1-8)
    run_id="g1head-r$run-$digest"
    echo "=== RUN $run eval $run_id $(date -Is) ==="
    .venv-linux/bin/python scripts/eval_predictions.py \
        --dataset data/SWE-bench_Verified.jsonl \
        --predictions "$pred" \
        --run-id "$run_id" \
        --workers 2 --timeout 900
    echo "=== RUN $run done $(date -Is) ==="
done

echo "=== SUMMARY $(date -Is) ==="
.venv-linux/bin/python scripts/g1_summary.py "logs/evaluation/g1head-*/results.json"
echo "=== G1 DRIVER DONE $(date -Is) ==="
