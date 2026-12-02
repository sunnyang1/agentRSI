#!/usr/bin/env bash
# Resume the dev arms after the OOM interruption:
#   1. finish the two missing iterative tasks,
#   2. merge them with the four already-completed tasks,
#   3. run the three untouched arms.
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 1
: "${DEEPSEEK_API_KEY:?DEEPSEEK_API_KEY is not set}"

PLAN=experiments/realfix_30_plan_v3_think6.json
ROOT=artifacts/predictions/deepseek-v3-arms
WORK=artifacts/deepseek-v3-arms
SANDBOX=artifacts/sandbox-dev

# The interrupted matplotlib run has no trace; remove it so it can be retried.
rm -rf "$WORK/iterative/matplotlib__matplotlib-25332"
rm -f "$ROOT/iterative-resume.jsonl" "$ROOT/iterative-resume.jsonl.partial"
# The original client.json records all six dev tasks; keep it for provenance and
# let this subset run write its own.
if [ -f "$WORK/iterative/client.json" ] && [ ! -f "$WORK/iterative/client.full.json" ]; then
    mv "$WORK/iterative/client.json" "$WORK/iterative/client.full.json"
fi

echo "=== iterative resume start $(date -Is) ==="
.venv-linux/bin/python experiments/exp_fides_realfix_run.py run \
    --manifest experiments/realfix_30_manifest.json \
    --plan "$PLAN" --arm iterative \
    --instance-id matplotlib__matplotlib-25332 \
    --instance-id pytest-dev__pytest-7432 \
    --base-url https://api.deepseek.com \
    --api-key-env DEEPSEEK_API_KEY \
    --max-output-tokens 32768 --reasoning-effort low --model-timeout 900 \
    --repository-cache artifacts/repositories \
    --predictions "$ROOT/iterative-resume.jsonl" \
    --work-dir "$WORK" \
    --sandbox-command .venv-linux/bin/python experiments/realfix_swebench_sandbox.py \
        --dataset data/SWE-bench_Verified.jsonl --model-name deepseek-flash \
        --work-root "$SANDBOX/iterative" --timeout 1800 \
    || { echo "=== iterative resume FAILED $(date -Is) ==="; exit 1; }

.venv-linux/bin/python scripts/merge_predictions.py \
    experiments/realfix_30_manifest.json "$ROOT/iterative.jsonl" \
    "$ROOT/iterative.jsonl.partial" "$ROOT/iterative-resume.jsonl" \
    || { echo "=== merge FAILED $(date -Is) ==="; exit 1; }

echo "=== remaining arms start $(date -Is) ==="
ARMS="greedy fides_single_line fides_full_archive" \
    PLAN="$PLAN" bash scripts/run_dev_arms_v3_linux.sh
echo "=== resume driver done $(date -Is) ==="
