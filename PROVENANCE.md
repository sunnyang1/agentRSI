# Provenance — RealFix-30 evaluation snapshot

**Snapshot:** 2026-12-02, workspace `agentRSI`
**Purpose:** create the first version-control baseline for the FIDES RealFix-30 evaluation and preserve
its evidence before further changes.

## Upstream source

| Field | Value |
|---|---|
| Repository | `sunnyang1/FIDES` |
| Branch | `feat/fides-eval-realfix` |
| Resolved commit (per experiment report §2) | `9d5aa61e0da67a9241b3f7b9c89da39524ff6f80` |
| Acquisition | codeload ZIP through a mirror (git clone was reset twice), extracted 2026-11-22 |
| Source ZIP | `../FIDES-feat-fides-eval-realfix.zip` (4,474,556 bytes) |
| Source ZIP SHA-256 | `DEFECC11BF66CD5127D1F39EC04809033BD14E8B1C568311EAF09C10CA1AE94F` |

The extracted tree had **no `.git` metadata**, so this commit is the first local history. It cannot be
reconstructed from the upstream commit alone: the working tree contains local additions listed below.

## Local additions (not in the upstream commit)

- `experiments/realfix_model.py`, `realfix_context.py`, `realfix_search.py`, `realfix_runner.py`
- `experiments/exp_fides_realfix_run.py`
- `experiments/realfix_swebench_sandbox.py`, `realfix_heldout_sandbox.py`
- `tests/test_realfix_*.py` (selector, model, context, search, runner, CLI, both sandboxes)
- `docs/fides_eval_v0_1.md`
- `experiments/realfix_30_{manifest,plan,source}.json`, `realfix_30_pilot_status.json`,
  `realfix_pilot_five_arm_results.json`
- `experiments/realfix_30_experiment_report_zh.md`
- `experiments/results/base.json`
- `artifacts/predictions/`, `artifacts/dev/`, `artifacts/heldout/`, `artifacts/pilot/`, `logs/evaluation/`

## Dataset provenance

SWE-bench/SWE-bench_Verified, test split, revision `78f471bf655a3137b2e8a75af1501690ec009ec3`,
downloaded via `hf-mirror.com` (the official endpoint timed out). Parquet SHA-256
`030cfd7f2a704c4c0226e7f104c725a3b41230b1d3517f9c915ad7ea5be3fa25`; JSONL SHA-256
`2d336d3f60d2a6496b21cf04ab73ed6cdd016eb52f19e1e4bb0328a278145d52`. Full record in
`experiments/realfix_30_source.json`.

## Runs recorded in this snapshot

| Field | Value |
|---|---|
| Model | `Qwen/Qwen2.5-Coder-3B-Instruct-GGUF` @ `f74adce6…`, Q4_K_M |
| Inference | llama.cpp `b12633`, Windows x86_64 CPU |
| Official harness | `swebench 5.0.2`, source commit `02e7a74f…`, Linux Docker (Ubuntu WSL) |
| Official results present | `base` only: 0/30 resolved (9 unresolved, 21 apply/eval errors, 0 infra) |
| Pilot | 5 arms × 1 dev task, all 0/1, identical patches |
| Incomplete | `iterative` 24/30, `greedy` 23/30, `fides_single_line` 5/30, `fides_full_archive` 0/30 held-out |

**Boundary:** this snapshot records evidence, not a finished result. No arm other than `base` has an
official 30-task score, and no significance or cost comparison has been produced.

## Notes

- The workspace-level `STATUS_AND_ROADMAP.md` lives one directory above this repository and is not
  part of this commit.
- `artifacts/repositories/` (1.6 GB of cloned benchmark repositories) and `.venv/` are intentionally
  excluded; see `.gitignore`.
- `artifacts/tmp/` and `.pytest_cache/` contain directories with a broken ACL from earlier sandboxed
  pytest runs and are excluded.
