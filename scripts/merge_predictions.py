"""Merge per-task RealFix predictions into one file in manifest order."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    manifest_path, output = Path(argv[1]), Path(argv[2])
    inputs = [Path(item) for item in argv[3:]]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dev_ids = [task["instance_id"] for task in manifest["tasks"] if task["split"] == "dev"]

    by_id: dict[str, dict] = {}
    for path in inputs:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                record = json.loads(line)
                by_id[record["instance_id"]] = record

    missing = [instance for instance in dev_ids if instance not in by_id]
    if missing:
        print(f"missing predictions: {missing}", file=sys.stderr)
        return 1

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="\n") as handle:
        for instance in dev_ids:
            handle.write(json.dumps(by_id[instance], ensure_ascii=False) + "\n")
    print(f"merged {len(dev_ids)} predictions into {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
