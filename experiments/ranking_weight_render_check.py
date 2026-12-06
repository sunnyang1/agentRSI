"""Stage-2 verification of a candidate ranking-weight config.

Stage 1 (ranking_weight_simulation.py) only measures Top-8 *file* presence.
This script renders the real ``context()`` with the candidate weights patched
and compares numbered gold-line visibility against the P0 audit baseline.
No model call, no patch application.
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
from experiments.context_visibility_audit import (  # noqa: E402
    evaluate_render,
    load_gold_index,
    parse_gold_patch,
)
from experiments.ranking_weight_simulation import (  # noqa: E402
    _cached_grep,
    baseline_sets,
    config_key,
    load_tasks,
)


def _git(*args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip())
    return proc.stdout


def render_task(task: dict, gold_patch: str, repo_cache: str, weights: tuple) -> dict:
    backtick, path_bonus, df_ratio = weights
    rc._BACKTICK_WEIGHT = backtick
    rc._PATH_BONUS_WEIGHT = path_bonus
    rc._MAX_RELEVANCE_DF_RATIO = df_ratio
    rc._grep_files_with_term = _cached_grep(rc._grep_files_with_term, {})
    entry: dict = {"instance_id": task["instance_id"]}
    owner, name = task["repo"].split("/")
    repo = Path(repo_cache) / owner / name
    if not (repo / ".git").exists():
        entry["error"] = f"repository not cached: {repo}"
        return entry
    try:
        reader = rc.GitRepositoryReader(repo)
        tree = reader._tree(task["base_commit"])
        by_path = {blob.path: blob for blob in tree}
        mentioned = {blob.path for blob in rc._mentioned_blobs(task["problem_statement"], by_path)}
        documentation = sorted(
            (blob for blob in tree if rc._documentation_rank(blob.path) is not None),
            key=lambda blob: rc._documentation_rank(blob.path) or (0, ""),
        )[: rc.MAX_METADATA_FILES]
        documented = {blob.path for blob in documentation}
        code, other, prose = [], set(), set()
        for blob in tree:
            if not rc._is_source_path(blob.path) or blob.path in documented:
                continue
            if rc._is_code_path(blob.path):
                code.append(blob)
            elif rc._is_prose_path(blob.path):
                prose.add(blob.path)
            else:
                other.add(blob.path)
        suffixes = tuple(sorted({Path(b.path).suffix.lower() for b in code}))
        ranked = rc._rank_code_by_relevance(
            code,
            task["problem_statement"],
            repository=repo,
            revision=task["base_commit"],
            suffixes=suffixes,
        )
        ranks = {blob.path: i + 1 for i, blob in enumerate(ranked)}
        tiers = {}
        for path in by_path:
            if path in mentioned:
                tiers[path] = "mentioned"
            elif path in documented:
                tiers[path] = "metadata"
            elif path in ranks:
                tiers[path] = f"code#{ranks[path]}"
            elif path in other:
                tiers[path] = "other"
            elif path in prose:
                tiers[path] = "prose"
            else:
                tiers[path] = "excluded"
        text = reader.context(task["base_commit"], task["problem_statement"], numbered=True)
    except Exception as exc:  # noqa: BLE001 - verification must report per-task failures
        entry["error"] = f"{type(exc).__name__}: {exc}"
        return entry
    entry["result"] = evaluate_render(text, parse_gold_patch(gold_patch), tiers)
    return entry


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backtick", type=float, required=True)
    parser.add_argument("--path-bonus", type=float, required=True)
    parser.add_argument("--df-ratio", type=float, required=True)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument(
        "--audit-report",
        type=Path,
        default=ROOT / "artifacts/context-visibility-audit-p0/report.json",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    weights = (args.backtick, args.path_bonus, args.df_ratio)
    tasks = load_tasks()
    if args.limit:
        tasks = tasks[: args.limit]
    gold_patches = load_gold_index(ROOT / "data/SWE-bench_Verified.jsonl")
    repo_cache = str(ROOT / "artifacts/repositories")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    entries: list[dict] = []
    if args.workers <= 1:
        for task in tasks:
            entry = render_task(
                task, gold_patches.get(task["instance_id"], ""), repo_cache, weights
            )
            entries.append(entry)
            print(f"[{len(entries)}/{len(tasks)}] {entry['instance_id']}", flush=True)
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futures = {
                pool.submit(
                    render_task,
                    task,
                    gold_patches.get(task["instance_id"], ""),
                    repo_cache,
                    weights,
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
    valid = [entry for entry in ordered if "result" in entry]
    totals = {
        "tasks": len(valid),
        "gold_files": sum(e["result"]["gold_files"] for e in valid),
        "gold_files_present": sum(e["result"]["gold_files_present"] for e in valid),
        "gold_lines_visible": sum(e["result"]["gold_lines_visible"] for e in valid),
        "all_hunks_visible": sum(e["result"]["gold_all_hunks_visible"] for e in valid),
        "tasks_with_any_gold_line_visible": sum(
            1 for e in valid if e["result"]["gold_lines_visible"] > 0
        ),
    }
    baseline = baseline_sets(args.audit_report)
    retained = 0
    retained_present = 0
    for entry in valid:
        found = {
            f["path"] for f in entry["result"]["files"] if f["present"]
        }
        orig = baseline.get(entry["instance_id"], {"present": [], "visible": []})
        retained += len(found & set(orig["visible"]))
        retained_present += len(found & set(orig["present"]))
    report = {
        "schema_version": "fides-ranking-render-check-v1",
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "head": _git("rev-parse", "HEAD").strip(),
        "config": {
            "backtick_weight": args.backtick,
            "path_bonus_weight": args.path_bonus,
            "df_ratio": args.df_ratio,
            "key": config_key(*weights),
            "context": {"numbered": True, "max_files": 8, "max_chars": 60000},
        },
        "totals": totals,
        "baseline_visible_files_retained": retained,
        "baseline_present_files_retained": retained_present,
        "audit_reference": str(args.audit_report),
        "tasks": ordered,
    }
    args.output.write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8", newline="\n"
    )
    print("CONFIG", config_key(*weights))
    print("TOTALS", totals)
    print("RETAINED", retained, "visible /", retained_present, "present")
    print("REPORT", args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
