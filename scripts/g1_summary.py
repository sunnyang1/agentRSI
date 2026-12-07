"""Summarize the three G1 repeats and check the mean criteria.

G1 (status.json): at a stated config and code version, mean resolved across
>=3 independent runs >= 2/6 AND mean admissible >= 90%.
"""

from __future__ import annotations

import glob
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEV_TOTAL = 6


def main() -> int:
    pattern = sys.argv[1] if len(sys.argv) > 1 else "logs/evaluation/g1head-*/results.json"
    runs = []
    for path in sorted(glob.glob(str(ROOT / pattern))):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        total = data["total_instances"]
        resolved = data["resolved_instances"]
        admissible = total - data["error_instances"] - data["empty_patch_instances"]
        runs.append(
            {
                "run_id": Path(path).parent.name,
                "total": total,
                "resolved": resolved,
                "admissible": admissible,
                "admissible_rate": admissible / total,
                "resolved_ids": data.get("resolved_ids", []),
                "infra": data.get("infra_failure_instances", 0),
            }
        )
    if not runs:
        print("no runs found", file=sys.stderr)
        return 2
    mean_resolved = sum(run["resolved"] for run in runs) / len(runs)
    mean_admissible = sum(run["admissible_rate"] for run in runs) / len(runs)
    summary = {
        "criterion": "mean resolved >= 2/6 and mean admissible >= 90% across >=3 runs",
        "runs": runs,
        "mean_resolved": mean_resolved,
        "mean_resolved_per_6": round(mean_resolved, 2),
        "mean_admissible_rate": round(mean_admissible, 4),
        "g1_resolved_met": mean_resolved >= 2.0,
        "g1_admissible_met": mean_admissible >= 0.90,
        "g1_met": mean_resolved >= 2.0 and mean_admissible >= 0.90,
    }
    output = ROOT / "experiments/results/g1-head-summary.json"
    output.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0 if summary["g1_met"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
