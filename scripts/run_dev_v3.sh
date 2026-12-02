#!/usr/bin/env bash
# Run the five-arm RealFix dev comparison under the frozen v3 baseline.
# Prerequisites: DEEPSEEK_API_KEY in the environment, WSL Ubuntu reachable, Docker running.
# Deliberately refuses to overwrite existing prediction evidence.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

: "${DEEPSEEK_API_KEY:?DEEPSEEK_API_KEY must be exported before running this script}"
if [ "${CONFIRM_DEVBURN:-}" != "1" ]; then
  echo "This runs up to 5 arms x 6 dev tasks with a hosted model (budget caps: 50k tokens / 12 calls per task)." >&2
  echo "Set CONFIRM_DEVBURN=1 to confirm the spend." >&2
  exit 2
fi
if ! command -v wsl.exe >/dev/null 2>&1; then
  echo "wsl.exe is not available; the official sandbox path requires Ubuntu WSL." >&2
  exit 2
fi

PLAN="experiments/realfix_30_plan_v3.json"
MANIFEST="experiments/realfix_30_manifest.json"
CACHE="artifacts/repositories"
PRED_ROOT="artifacts/predictions/dev_v3_think"
WORK_ROOT="artifacts/dev_v3_think"

IDS=(
  sympy__sympy-13798
  sphinx-doc__sphinx-9230
  astropy__astropy-8707
  pylint-dev__pylint-7080
  matplotlib__matplotlib-25332
  pytest-dev__pytest-7432
)
ARMS=(base iterative greedy fides_single_line fides_full_archive)

SANDBOX=(
  wsl.exe -d Ubuntu bash -lc
  "cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES && .venv-linux/bin/python experiments/realfix_swebench_sandbox.py --dataset data/SWE-bench_Verified.jsonl --model-name deepseek-flash --work-root artifacts/sandbox-v3 --timeout 1800"
)

COST_ARGS=()
if [ -n "${DEEPSEEK_PROMPT_USD_PER_M:-}" ]; then
  COST_ARGS+=(--prompt-cost-per-million "$DEEPSEEK_PROMPT_USD_PER_M")
fi
if [ -n "${DEEPSEEK_COMPLETION_USD_PER_M:-}" ]; then
  COST_ARGS+=(--completion-cost-per-million "$DEEPSEEK_COMPLETION_USD_PER_M")
fi

for ARM in "${ARMS[@]}"; do
  OUT="$PRED_ROOT/$ARM/all.jsonl"
  WORK="$WORK_ROOT/$ARM"
  if [ -e "$OUT" ]; then
    echo "SKIP $ARM: $OUT already exists"
    continue
  fi
  mkdir -p "$(dirname "$OUT")"

  GEN_ARGS=(
    --manifest "$MANIFEST" --plan "$PLAN" --arm "$ARM"
    --base-url https://api.deepseek.com/v1 --api-key-env DEEPSEEK_API_KEY
    --model-timeout 1800 --max-output-tokens 32768 --reasoning-effort low
    --repository-cache "$CACHE" --predictions "$OUT" --work-dir "$WORK"
    --sandbox-timeout 1800 "${COST_ARGS[@]}"
  )
  for ID in "${IDS[@]}"; do
    GEN_ARGS+=(--instance-id "$ID")
  done
  if [ "$ARM" != "base" ]; then
    GEN_ARGS+=(--sandbox-command "${SANDBOX[@]}")
  fi

  echo "GENERATE $ARM -> $OUT"
  .venv/Scripts/python.exe experiments/exp_fides_realfix_run.py run "${GEN_ARGS[@]}"

  RUN_ID="dev-v3-think-$(date -u +%Y%m%dT%H%M%SZ)-$ARM"
  echo "SCORE $ARM -> $RUN_ID"
  wsl.exe -d Ubuntu bash -lc \
    "cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES && .venv-linux/bin/python scripts/eval_predictions.py --dataset data/SWE-bench_Verified.jsonl --predictions $OUT --run-id $RUN_ID --workers 3 --timeout 900"
done

echo "Five-arm dev generation and official scoring complete. Inspect logs/evaluation/$RUN_ID and the traces under $WORK_ROOT before any held-out run."
