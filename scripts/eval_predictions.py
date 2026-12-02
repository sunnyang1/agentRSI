"""Run the official SWE-bench harness over a predictions file.

The adapter in `realfix_swebench_sandbox.py` evaluates one candidate at a time;
this script evaluates a complete per-arm prediction file (dev or held-out) and
leaves the raw `logs/evaluation/<run_id>/` evidence in place.

Run it inside Linux/WSL so the official `eval.sh` keeps LF line endings:

    .venv-linux/bin/python scripts/eval_predictions.py \
      --dataset data/SWE-bench_Verified.jsonl \
      --predictions artifacts/predictions/deepseek-dev/base.jsonl \
      --run-id deepseek-dev-base-<sha8> --workers 3 --timeout 900
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _instance_ids(predictions: Path) -> list[str]:
    ids: list[str] = []
    for line in predictions.read_text(encoding="utf-8").splitlines():
        if line.strip():
            ids.append(json.loads(line)["instance_id"])
    return ids


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--predictions", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--instance-ids", nargs="*")
    args = parser.parse_args(argv)

    predictions = Path(args.predictions).resolve()
    instance_ids = args.instance_ids or _instance_ids(predictions)
    if not instance_ids:
        print("no instances selected", file=sys.stderr)
        return 2

    from swebench.harness.run_evaluation import main as run_evaluation

    run_evaluation(
        dataset_name=str(Path(args.dataset).resolve()),
        split="test",
        instance_ids=instance_ids,
        predictions_path=str(predictions),
        max_workers=args.workers,
        open_file_limit=4096,
        run_id=args.run_id,
        timeout=args.timeout,
        rewrite_reports=False,
        modal=False,
        task_repo=None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
