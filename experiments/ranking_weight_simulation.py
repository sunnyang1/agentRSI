"""Offline Top-8 recall simulation for relevance-ranking weight changes.

For every task in the 60-task audit set, this script caches the (deterministic)
``git grep -l`` term→file matches once, then replays ``_rank_code_by_relevance``
under a grid of backtick/path-bonus/DF-ratio weights. It rebuilds the exact
candidate order used by ``context()`` (mentioned → metadata → ranked code →
other → prose) and measures whether each official gold-patch file lands in the
first eight candidates. No LLM calls, no patch application, no context render.

Stage 1 output is a recall/retention table across the grid; a follow-up render
step is required before claiming any change in *line* visibility.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import experiments.realfix_context as rc  # noqa: E402
from experiments.context_visibility_audit import load_gold_index, parse_gold_patch  # noqa: E402

BACKTICK_GRID = (1.0, 2.0, 3.0, 4.0, 6.0, 8.0)
PATH_GRID = (0.0, 1.0, 2.0, 3.0, 4.0, 6.0, 8.0)
DF_GRID = (0.3, 0.5, 0.7, 0.9, 1.0)
MAX_FILES = 8

TARGETS = {
    "pylint-dev__pylint-7080": "pylint/lint/expand_modules.py",
    "sphinx-doc__sphinx-9230": "sphinx/util/docfields.py",
}


def config_key(backtick: float, path_bonus: float, df_ratio: float) -> str:
    return f"B{backtick:g}_P{path_bonus:g}_D{df_ratio:g}"


def _git(*args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip())
    return proc.stdout


def load_tasks() -> list[dict]:
    tasks: list[dict] = []
    seen: set[str] = set()
    for name in ("realfix_30_manifest.json", "realfix_30_manifest_extension30.json"):
        data = json.loads((ROOT / "experiments" / name).read_text(encoding="utf-8"))
        for task in data["tasks"]:
            if task["instance_id"] in seen:
                continue
            seen.add(task["instance_id"])
            tasks.append(task)
    return tasks


def _cached_grep(original, cache: dict):
    def wrapper(repository, revision, term, suffix, timeout):
        key = (str(repository), revision, term, suffix)
        if key not in cache:
            cache[key] = original(repository, revision, term, suffix, timeout)
        return cache[key]

    return wrapper


def candidate_paths(
    task: dict, reader, ranked_code: list, tree: list
) -> tuple[list[str], dict[str, int]]:
    """Rebuild the first ``MAX_FILES`` candidates of ``context()`` exactly."""
    by_path = {blob.path: blob for blob in tree}
    mentioned = rc._mentioned_blobs(task["problem_statement"], by_path)
    documentation = sorted(
        (blob for blob in tree if rc._documentation_rank(blob.path) is not None),
        key=lambda blob: rc._documentation_rank(blob.path) or (0, ""),
    )[: rc.MAX_METADATA_FILES]
    documented = {blob.path for blob in documentation}
    other: list[str] = []
    prose: list[str] = []
    for blob in tree:
        if not rc._is_source_path(blob.path) or blob.path in documented:
            continue
        if rc._is_code_path(blob.path):
            continue  # supplied as ranked_code
        if rc._is_prose_path(blob.path):
            prose.append(blob.path)
        else:
            other.append(blob.path)
    ordered = [
        *(blob.path for blob in mentioned),
        *(blob.path for blob in documentation),
        *(blob.path for blob in ranked_code),
        *sorted(other),
        *sorted(prose),
    ]
    positions: dict[str, int] = {}
    for index, path in enumerate(ordered[:MAX_FILES], 1):
        positions.setdefault(path, index)
    return ordered[:MAX_FILES], positions


def simulate_task(task: dict, gold_patch: str, repo_cache: str) -> dict:
    """Simulate all weight configs for one task in a worker process."""
    entry: dict = {"instance_id": task["instance_id"], "configs": {}}
    owner, name = task["repo"].split("/")
    repo = Path(repo_cache) / owner / name
    if not (repo / ".git").exists():
        entry["error"] = f"repository not cached: {repo}"
        return entry
    reader = rc.GitRepositoryReader(repo)
    revision = task["base_commit"]
    try:
        tree = reader._tree(revision)
        gold_files = parse_gold_patch(gold_patch)
    except Exception as exc:  # noqa: BLE001 - audit must report per-task failures
        entry["error"] = f"{type(exc).__name__}: {exc}"
        return entry
    if not gold_files:
        entry["error"] = "no gold patch files found"
        return entry

    documented = {
        blob.path for blob in tree if rc._documentation_rank(blob.path) is not None
    }
    code = [
        blob
        for blob in tree
        if rc._is_source_path(blob.path)
        and rc._is_code_path(blob.path)
        and blob.path not in documented
    ]
    if not code:
        entry["error"] = "no code blobs"
        return entry
    suffixes = tuple(sorted({Path(blob.path).suffix.lower() for blob in code}))
    grep_cache: dict = {}
    rc._grep_files_with_term = _cached_grep(rc._grep_files_with_term, grep_cache)
    gold_paths = sorted(gold_files)
    target = TARGETS.get(task["instance_id"])

    for backtick in BACKTICK_GRID:
        for path_bonus in PATH_GRID:
            for df_ratio in DF_GRID:
                rc._BACKTICK_WEIGHT = backtick
                rc._PATH_BONUS_WEIGHT = path_bonus
                rc._MAX_RELEVANCE_DF_RATIO = df_ratio
                try:
                    ranked = rc._rank_code_by_relevance(
                        code,
                        task["problem_statement"],
                        repository=repo,
                        revision=revision,
                        suffixes=suffixes,
                    )
                    top, positions = candidate_paths(task, reader, ranked, tree)
                except Exception as exc:  # noqa: BLE001
                    entry["error"] = f"{type(exc).__name__}: {exc}"
                    return entry
                positions_by_path = {blob.path: i for i, blob in enumerate(ranked, 1)}
                entry["configs"][config_key(backtick, path_bonus, df_ratio)] = {
                    "positions": {p: positions.get(p) for p in gold_paths},
                    "target_rank": positions_by_path.get(target) if target else None,
                    "target_position": positions.get(target) if target else None,
                    "top8": top,
                }
    return entry


def baseline_sets(audit_report: Path) -> dict[str, dict]:
    data = json.loads(audit_report.read_text(encoding="utf-8"))
    sets: dict[str, dict] = {}
    for task in data["tasks"]:
        files = task.get("current", {}).get("files", [])
        sets[task["instance_id"]] = {
            "present": sorted(f["path"] for f in files if f["present"]),
            "visible": sorted(f["path"] for f in files if f["line_visible"]),
        }
    return sets


def aggregate(entries: list[dict], baseline: dict[str, dict]) -> dict[str, dict]:
    metrics: dict[str, dict] = {}
    keys = entries[0]["configs"] if entries and "configs" in entries[0] else {}
    for key in keys:
        present = visible_retained = present_retained = 0
        tasks_any = 0
        target_both = 0
        for entry in entries:
            if "configs" not in entry:
                continue
            cfg = entry["configs"][key]
            positions = cfg["positions"]
            found = [path for path, pos in positions.items() if pos is not None]
            present += len(found)
            tasks_any += 1 if found else 0
            base = baseline.get(entry["instance_id"], {"present": [], "visible": []})
            visible_retained += len(set(found) & set(base["visible"]))
            present_retained += len(set(found) & set(base["present"]))
            if entry["instance_id"] in TARGETS:
                target_both += 1 if cfg["target_position"] is not None else 0
        metrics[key] = {
            "gold_files_present": present,
            "tasks_with_any_present": tasks_any,
            "visible_files_retained": visible_retained,
            "present_files_retained": present_retained,
            "targets_in_top8": target_both,
        }
    return metrics


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=0, help="simulate only first N tasks")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument(
        "--audit-report",
        type=Path,
        default=ROOT / "artifacts/context-visibility-audit-p0/report.json",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    tasks = load_tasks()
    if args.limit:
        tasks = tasks[: args.limit]
    gold_patches = load_gold_index(ROOT / "data/SWE-bench_Verified.jsonl")
    repo_cache = str(ROOT / "artifacts/repositories")
    baseline = baseline_sets(args.audit_report)
    args.output.parent.mkdir(parents=True, exist_ok=True)

    entries: list[dict] = []
    if args.workers <= 1:
        for task in tasks:
            entry = simulate_task(task, gold_patches.get(task["instance_id"], ""), repo_cache)
            entries.append(entry)
            print(f"[{len(entries)}/{len(tasks)}] {entry['instance_id']}", flush=True)
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futures = {
                pool.submit(
                    simulate_task, task, gold_patches.get(task["instance_id"], ""), repo_cache
                ): task
                for task in tasks
            }
            for done, future in enumerate(as_completed(futures), 1):
                entry = future.result()
                entries.append(entry)
                print(
                    f"[{done}/{len(tasks)}] {entry['instance_id']}: {entry.get('error', 'none')}",
                    flush=True,
                )
    by_id = {entry["instance_id"]: entry for entry in entries}
    ordered = [by_id[t["instance_id"]] for t in tasks if t["instance_id"] in by_id]
    metrics = aggregate(ordered, baseline)

    report = {
        "schema_version": "fides-ranking-weight-sim-v1",
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "head": _git("rev-parse", "HEAD").strip(),
        "config_grid": {
            "backtick_weights": list(BACKTICK_GRID),
            "path_bonus_weights": list(PATH_GRID),
            "df_ratios": list(DF_GRID),
            "current": config_key(3.0, 2.0, 0.5),
        },
        "task_count": len(ordered),
        "baseline_reference": str(args.audit_report),
        "metrics": metrics,
        "tasks": ordered,
    }
    args.output.write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8", newline="\n"
    )
    ranked = sorted(
        metrics.items(),
        key=lambda kv: (
            -kv[1]["gold_files_present"],
            -kv[1]["visible_files_retained"],
            -kv[1]["targets_in_top8"],
            kv[0],
        ),
    )
    print("TOP CONFIGS (recall first):")
    for key, value in ranked[:12]:
        print(f"  {key:16s} {value}")
    print("TARGET CONFIGS (both targets in Top-8):")
    for key, value in sorted(
        (kv for kv in metrics.items() if kv[1]["targets_in_top8"] == 2),
        key=lambda kv: (-kv[1]["gold_files_present"], -kv[1]["visible_files_retained"], kv[0]),
    )[:12]:
        print(f"  {key:16s} {value}")
    current = metrics.get(config_key(3.0, 2.0, 0.5))
    print("CURRENT", current)
    print("REPORT", args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
