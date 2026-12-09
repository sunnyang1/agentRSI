"""Dev-only harness diagnostic: are gold edit locations visible in scaffold-v3 context?

Runs the same numbered rendering the model sees and compares visible lines/files
with the official gold patch, for the six M3 dev tasks only. LLM-free, no tests.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path("/mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES")
sys.path.insert(0, str(ROOT))

import experiments.realfix_context as rc  # noqa: E402
from experiments.context_visibility_audit import (  # noqa: E402
    evaluate_render,
    parse_gold_patch,
)

MANIFEST = ROOT / "experiments/realfix_30_manifest.json"
DATASET = ROOT / "data/SWE-bench_Verified.jsonl"
OUTPUT = ROOT / "experiments/m3/context_visibility.json"


def main() -> int:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    dev = [task for task in manifest["tasks"] if task["split"] == "dev"]
    gold: dict[str, str] = {}
    with DATASET.open(encoding="utf-8") as handle:
        for line in handle:
            record = json.loads(line)
            gold[record["instance_id"]] = record.get("patch", "")
    entries = []
    for task in dev:
        owner, name = task["repo"].split("/")
        repo = ROOT / "artifacts/repositories" / owner / name
        reader = rc.GitRepositoryReader(repo)
        text = reader.context(
            task["base_commit"], task["problem_statement"], numbered=True
        )
        parsed = parse_gold_patch(gold[task["instance_id"]])
        rendered = evaluate_render(text, parsed, None)
        entry = {
            "instance_id": task["instance_id"],
            "split": task["split"],
            **rendered,
        }
        entries.append(entry)
        print(
            f"{task['instance_id']:32} files_visible={rendered['gold_files_present']}/"
            f"{rendered['gold_files']} lines_visible={rendered.get('gold_lines_visible')}/"
            f"{rendered['gold_files']} hunks={rendered.get('all_hunks_visible', 'n/a')}"
        )
    valid = [entry for entry in entries if "error" not in entry]
    aggregate = {
        "tasks": len(valid),
        "gold_files": sum(entry["gold_files"] for entry in valid),
        "gold_files_present": sum(entry["gold_files_present"] for entry in valid),
        "gold_lines_visible": sum(entry["gold_lines_visible"] for entry in valid),
        "task_hit_rate": round(
            sum(1 for entry in valid if entry["gold_lines_visible"] > 0) / len(valid), 4
        )
        if valid
        else None,
        "file_recall": round(
            sum(entry["gold_files_present"] for entry in valid)
            / max(1, sum(entry["gold_files"] for entry in valid)),
            4,
        ),
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(
        json.dumps(
            {"note": "numered scaffold-v3 context vs gold new-file line ranges; dev six tasks",
             "aggregate": aggregate, "tasks": entries},
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps(aggregate, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
