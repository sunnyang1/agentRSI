"""Re-score with LF newlines for eval.sh (Windows write_text defaults to CRLF).

The official swebench harness writes eval.sh via ``Path.write_text`` with no
``newline`` argument, which emits CRLF on Windows.  Inside the Linux eval
container those CR bytes end up in git pathspecs (e.g. ``test_header.py\r``)
and every test fails, producing a spurious 0/6.  This wrapper patches only
eval.sh writes to force LF; all other writes keep their original behaviour.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ORIGINAL_WRITE_TEXT = Path.write_text


def _lf_eval_write_text(self, data, encoding=None, errors=None, newline=None):
    if self.name == "eval.sh" and newline is None:
        newline = "\n"
    return _ORIGINAL_WRITE_TEXT(self, data, encoding=encoding, errors=errors, newline=newline)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--predictions", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()

    Path.write_text = _lf_eval_write_text  # type: ignore[assignment]
    try:
        from swebench.harness.run_evaluation import main as run_evaluation

        ids = [
            json.loads(line)["instance_id"]
            for line in Path(args.predictions).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        run_evaluation(
            dataset_name=str(Path(args.dataset).resolve()),
            split="test",
            instance_ids=ids,
            predictions_path=str(Path(args.predictions).resolve()),
            max_workers=args.workers,
            open_file_limit=4096,
            run_id=args.run_id,
            timeout=args.timeout,
            rewrite_reports=False,
            modal=False,
            task_repo=None,
        )
    finally:
        Path.write_text = _ORIGINAL_WRITE_TEXT  # type: ignore[assignment]
    return 0


if __name__ == "__main__":
    sys.exit(main())
