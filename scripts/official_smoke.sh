#!/usr/bin/env bash
# Official-harness smoke test for one dev task (G0 check).
#
# Re-scores the already-committed base pilot patch for sympy__sympy-13798 through
# the project's own adapter. No model is called and no new prediction is created:
# this only proves that Docker + WSL + swebench + the adapter can produce an
# official score. Fails closed if the adapter does not return JSON.
set -euo pipefail
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 1

REQ="$(mktemp)"
trap 'rm -f "$REQ"' EXIT

.venv-linux/bin/python - "$REQ" <<'PY'
import json, sys

instance = "sympy__sympy-13798"
manifest = json.load(open("experiments/realfix_30_manifest.json", encoding="utf-8"))
task = next(t for t in manifest["tasks"] if t["instance_id"] == instance)
preds = [
    json.loads(line)
    for line in open("artifacts/predictions/base.pilot.jsonl", encoding="utf-8")
    if line.strip()
]
patch = next(p["model_patch"] for p in preds if p["instance_id"] == instance)
request = {
    "task": {k: task[k] for k in ("instance_id", "repo", "problem_statement", "base_commit", "split")},
    "patch": patch,
    "allowed_feedback": "dev-container-feedback",
}
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    json.dump(request, handle, ensure_ascii=False)
PY

exec .venv-linux/bin/python experiments/realfix_swebench_sandbox.py \
  --dataset data/SWE-bench_Verified.jsonl \
  --model-name 'qwen2.5-coder-3b-instruct-q4_k_m@f74adce6aa16316c625447af059dbebe4983757c' \
  --work-root artifacts/sandbox-envcheck \
  --timeout 900 < "$REQ"
