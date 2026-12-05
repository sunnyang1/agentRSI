"""Build a deterministic held-out extension manifest from SWE-bench Verified.

Excludes every instance already used by realfix_30_manifest.json, then samples
with a fixed seed and caps the django share (large repo: git grep/lazy-fetch are
slow and flaky). Output is a manifest with the same schema as the frozen one so
the existing runner accepts it unchanged; every task is labelled split=held_out.
"""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter, defaultdict
from pathlib import Path

MAX_DJANGO_SHARE = 0.40


def build(dataset: Path, base_manifest: Path, output: Path, n: int, seed: int) -> None:
    records = [json.loads(line) for line in dataset.read_text(encoding="utf-8").splitlines()]
    used = {
        task["instance_id"]
        for task in json.loads(base_manifest.read_text(encoding="utf-8"))["tasks"]
    }
    pool = [record for record in records if record["instance_id"] not in used]
    if len(pool) < n:
        raise SystemExit(f"candidate pool has only {len(pool)} tasks, requested {n}")

    rng = random.Random(seed)
    by_repo: dict[str, list[dict]] = defaultdict(list)
    for record in pool:
        by_repo[record["repo"]].append(record)
    for tasks in by_repo.values():
        tasks.sort(key=lambda record: record["instance_id"])
        rng.shuffle(tasks)

    selected: list[dict] = []
    django_cap = int(n * MAX_DJANGO_SHARE)
    django_taken = 0
    # Round-robin across repos so each repo contributes before any repeats.
    repos = sorted(by_repo, key=lambda repo: (-len(by_repo[repo]), repo))
    cursors = {repo: 0 for repo in repos}
    while len(selected) < n:
        progressed = False
        for repo in repos:
            if len(selected) >= n:
                break
            if repo == "django/django" and django_taken >= django_cap:
                continue
            index = cursors[repo]
            if index >= len(by_repo[repo]):
                continue
            selected.append(by_repo[repo][index])
            cursors[repo] += 1
            progressed = True
            if repo == "django/django":
                django_taken += 1
        if not progressed:
            break

    fields = ("instance_id", "repo", "problem_statement", "base_commit")
    tasks = [
        {**{key: record[key] for key in fields}, "split": "held_out"} for record in selected
    ]
    manifest = {
        "suite": "swebench_verified_extension",
        "selector_version": "heldout-extension-v1",
        "status": "out-of-calibration extension; disjoint from realfix_30_manifest.json",
        "source_file": str(dataset),
        "selection": {
            "seed": seed,
            "requested": n,
            "excluded_instance_ids": sorted(used),
            "max_django_share": MAX_DJANGO_SHARE,
        },
        "tasks": tasks,
        "boundary": (
            "Independent held-out extension for statistical power only. Not part of "
            "the frozen v3 calibration or the original 30-task manifest."
        ),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    counts = Counter(task["repo"] for task in tasks)
    print(f"wrote {output}: {len(tasks)} tasks, repos={dict(counts)}")
    overlap = set(used) & {task["instance_id"] for task in tasks}
    print(f"overlap with base manifest: {len(overlap)} (must be 0)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=Path("data/SWE-bench_Verified.jsonl"))
    parser.add_argument("--base-manifest", type=Path, default=Path("experiments/realfix_30_manifest.json"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--n", type=int, default=30)
    parser.add_argument("--seed", type=int, default=20261205)
    args = parser.parse_args()
    build(args.dataset, args.base_manifest, args.output, args.n, args.seed)
