"""Offline audit: can base-commit context expose gold-patch edit locations?

LLM-free and patch-free at the model side: render ``GitRepositoryReader.context``
exactly as scaffold-v3 does, then compare visible numbered lines with the
new-file line ranges of each task's official SWE-bench gold patch. The
pre-fix implementation from a baseline commit is rendered on the same tasks so
the before/after effect is measurable. No model calls, no checkout, no tests.
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import inspect
import json
import re
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import experiments.realfix_context as rc  # noqa: E402

HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
BEGIN_RE = re.compile(r"^--- BEGIN FILE: (.+?) ---$")
NUM_RE = re.compile(r"^\s*(\d+) \| ")
OMIT_RE = re.compile(r"\[lines (\d+)-(\d+) omitted\]")
TRUNC_RE = re.compile(r"\[file truncated: showing (\d+) of (\d+) lines\]")


def _git(*args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip())
    return proc.stdout


def load_gold_index(path: Path) -> dict[str, str]:
    gold: dict[str, str] = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            gold[row["instance_id"]] = row.get("patch") or ""
    return gold


def parse_gold_patch(patch: str) -> dict[str, dict]:
    """Extract new-file hunk ranges and added lines from a unified diff."""
    files: dict[str, dict] = {}
    current: str | None = None
    new_line: int | None = None
    for raw in patch.splitlines():
        if raw.startswith("diff --git "):
            current = None
            new_line = None
            continue
        if raw.startswith("+++ "):
            path = raw[4:].strip()
            if path.startswith("b/"):
                path = path[2:]
            if path == "/dev/null":
                current = None
            else:
                current = path
                files.setdefault(current, {"hunks": [], "hunk_lines": set(), "added": []})
            new_line = None
            continue
        if raw.startswith("--- "):
            new_line = None
            continue
        if current and raw.startswith("@@"):
            match = HUNK_RE.match(raw)
            if not match:
                continue
            start = int(match.group(1))
            count = int(match.group(2) or 1)
            end = start if count == 0 else start + count - 1
            files[current]["hunks"].append([start, end])
            files[current]["hunk_lines"].update(range(start, end + 1))
            new_line = start
            continue
        if current and new_line is not None:
            if raw.startswith("+") and not raw.startswith("+++ "):
                files[current]["added"].append(new_line)
                new_line += 1
            elif raw.startswith("-") and not raw.startswith("--- "):
                continue
            elif raw.startswith("\\"):
                continue
            else:
                new_line += 1
    for entry in files.values():
        entry["hunk_lines"] = sorted(entry["hunk_lines"])
    return files


def parse_context_render(text: str) -> dict:
    """Extract included files and visible/omitted line numbers from context."""
    files: dict[str, dict] = {}
    current: str | None = None
    for raw in text.splitlines():
        begin = BEGIN_RE.match(raw)
        if begin:
            current = begin.group(1)
            files.setdefault(
                current,
                {"visible": set(), "omitted": [], "truncated": None, "order": len(files) + 1},
            )
            continue
        if raw.startswith("--- END FILE: "):
            current = None
            continue
        if current is None:
            continue
        numbered = NUM_RE.match(raw)
        if numbered:
            files[current]["visible"].add(int(numbered.group(1)))
            continue
        omitted = OMIT_RE.search(raw)
        if omitted:
            files[current]["omitted"].append([int(omitted.group(1)), int(omitted.group(2))])
            continue
        truncated = TRUNC_RE.search(raw)
        if truncated:
            files[current]["truncated"] = [int(truncated.group(1)), int(truncated.group(2))]
    return files


def compute_tiers(mod, task: dict, reader) -> dict[str, str]:
    """Classify each blob into the candidate tier used by context()."""
    tree = reader._tree(task["base_commit"])
    by_path = {blob.path: blob for blob in tree}
    mentioned = {blob.path for blob in mod._mentioned_blobs(task["problem_statement"], by_path)}
    documentation = sorted(
        (blob for blob in tree if mod._documentation_rank(blob.path) is not None),
        key=lambda blob: mod._documentation_rank(blob.path) or (0, ""),
    )[: mod.MAX_METADATA_FILES]
    documented = {blob.path for blob in documentation}
    code, other, prose = [], set(), set()
    for blob in tree:
        if not mod._is_source_path(blob.path) or blob.path in documented:
            continue
        if mod._is_code_path(blob.path):
            code.append(blob)
        elif mod._is_prose_path(blob.path):
            prose.add(blob.path)
        else:
            other.add(blob.path)
    suffixes = tuple(sorted({Path(b.path).suffix.lower() for b in code}))
    ranked = mod._rank_code_by_relevance(
        code,
        task["problem_statement"],
        repository=reader.repository,
        revision=task["base_commit"],
        suffixes=suffixes,
    )
    ranks = {blob.path: index + 1 for index, blob in enumerate(ranked)}
    tiers: dict[str, str] = {}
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
    return tiers


def evaluate_render(text: str, gold_files: dict, tiers: dict | None) -> dict:
    rendered = parse_context_render(text)
    order = {path: entry["order"] for path, entry in rendered.items()}
    details = []
    for path, gold in sorted(gold_files.items()):
        entry = rendered.get(path)
        hunk_lines = set(gold["hunk_lines"])
        added = set(gold["added"])
        target = added or hunk_lines
        visible = entry["visible"] if entry else set()
        details.append(
            {
                "path": path,
                "present": entry is not None,
                "position": order.get(path),
                "tier": tiers.get(path, "n/a") if tiers else "n/a",
                "hunk_lines": len(hunk_lines),
                "hunk_lines_visible": len(hunk_lines & visible),
                "added_lines": len(added),
                "added_lines_visible": len(added & visible),
                "target_lines": len(target),
                "target_lines_visible": len(target & visible),
                "line_visible": bool(target & visible) if target else None,
                "all_hunks_visible": all(
                    bool(set(range(start, end + 1)) & visible) for start, end in gold["hunks"]
                ),
                "truncated": entry["truncated"] if entry else None,
                "omitted_ranges": entry["omitted"] if entry else [],
            }
        )
    included = [d for d in details if d["present"]]
    return {
        "chars": len(text),
        "files_included": len(rendered),
        "gold_files": len(details),
        "gold_files_present": len(included),
        "gold_lines_visible": sum(1 for d in details if d["line_visible"]),
        "gold_all_hunks_visible": sum(1 for d in details if d["all_hunks_visible"]),
        "files": details,
    }


def _cached_rank(original, cache: dict):
    """Memoize deterministic relevance ranking within one audited task."""

    def wrapper(blobs, problem_statement, *, repository, revision, timeout=300, suffixes=(".py",)):
        key = (str(repository), revision, problem_statement, suffixes)
        if key not in cache:
            cache[key] = original(
                blobs,
                problem_statement,
                repository=repository,
                revision=revision,
                timeout=timeout,
                suffixes=suffixes,
            )
        return cache[key]

    return wrapper


def load_baseline_module(destination: Path):
    """Load the pre-fix context module dumped to ``destination`` by main()."""
    spec = importlib.util.spec_from_file_location("realfix_context_baseline", destination)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load baseline module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def audit_task(task: dict, baseline_path: str, repo_cache: str, gold_patch: str) -> dict:
    """Render one task in a worker process; return a JSON-serializable entry."""
    baseline_module = load_baseline_module(Path(baseline_path))
    rc._rank_code_by_relevance = _cached_rank(rc._rank_code_by_relevance, {})
    baseline_module._rank_code_by_relevance = _cached_rank(
        baseline_module._rank_code_by_relevance, {}
    )
    entry: dict = {
        "index": task["_index"],
        "instance_id": task["instance_id"],
        "manifest": task["_manifest"],
        "split": task["split"],
        "base_commit": task["base_commit"],
    }
    owner, name = task["repo"].split("/")
    repo_path = Path(repo_cache) / owner / name
    if not (repo_path / ".git").exists():
        entry["error"] = f"repository not cached: {repo_path}"
        return entry
    reader = rc.GitRepositoryReader(repo_path)
    gold_files = parse_gold_patch(gold_patch)
    entry["gold_files"] = sorted(gold_files)
    if not gold_files:
        entry["error"] = "no gold patch files found"
        return entry
    tiers = compute_tiers(rc, task, reader)
    try:
        current_text = reader.context(
            task["base_commit"], task["problem_statement"], numbered=True
        )
        old_text = baseline_module.GitRepositoryReader(repo_path).context(
            task["base_commit"], task["problem_statement"], numbered=True
        )
    except Exception as exc:  # noqa: BLE001 - audit must report per-task failures
        entry["error"] = f"{type(exc).__name__}: {exc}"
        return entry
    entry["current"] = evaluate_render(current_text, gold_files, tiers)
    entry["baseline"] = evaluate_render(old_text, gold_files, None)
    return entry


def aggregate(results: list[dict], key: str) -> dict:
    valid = [r for r in results if key in r]
    files = sum(r[key]["gold_files"] for r in valid)
    present = sum(r[key]["gold_files_present"] for r in valid)
    lines = sum(r[key]["gold_lines_visible"] for r in valid)
    all_hunks = sum(r[key]["gold_all_hunks_visible"] for r in valid)
    tasks_hit = sum(1 for r in valid if r[key]["gold_lines_visible"] > 0)
    return {
        "tasks": len(valid),
        "gold_files": files,
        "gold_files_present": present,
        "file_recall": round(present / files, 4) if files else None,
        "gold_lines_visible": lines,
        "line_hit_rate": round(lines / files, 4) if files else None,
        "all_hunks_visible": all_hunks,
        "tasks_with_any_gold_line_visible": tasks_hit,
        "task_hit_rate": round(tasks_hit / len(valid), 4) if valid else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-commit", default=None, help="commit to compare against HEAD")
    parser.add_argument("--limit", type=int, default=0, help="audit only the first N tasks")
    parser.add_argument("--workers", type=int, default=1, help="parallel worker processes")
    parser.add_argument("--resume", action="store_true", help="skip ids already in results.jsonl")
    parser.add_argument(
        "--output", type=Path, default=ROOT / "artifacts/context-visibility-audit/report.json"
    )
    args = parser.parse_args()

    baseline = args.baseline_commit or _git("rev-parse", "HEAD~1").strip()
    head = _git("rev-parse", "HEAD").strip()
    output_dir = args.output.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    baseline_path = output_dir / "realfix_context_baseline.py"
    baseline_path.write_text(
        _git("show", f"{baseline}:experiments/realfix_context.py"),
        encoding="utf-8",
        newline="\n",
    )

    manifests = [
        ROOT / "experiments/realfix_30_manifest.json",
        ROOT / "experiments/realfix_30_manifest_extension30.json",
    ]
    tasks: list[dict] = []
    seen: set[str] = set()
    for path in manifests:
        data = json.loads(path.read_text(encoding="utf-8"))
        for task in data["tasks"]:
            if task["instance_id"] in seen:
                continue
            seen.add(task["instance_id"])
            task["_manifest"] = path.name
            task["_index"] = len(tasks) + 1
            tasks.append(task)
    if args.limit:
        tasks = tasks[: args.limit]

    results_path = output_dir / "results.jsonl"
    completed: set[str] = set()
    if args.resume and results_path.exists():
        for line in results_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                completed.add(json.loads(line)["instance_id"])
    pending = [task for task in tasks if task["instance_id"] not in completed]

    gold_patches = load_gold_index(ROOT / "data/SWE-bench_Verified.jsonl")
    repo_cache = ROOT / "artifacts/repositories"
    results = []
    if pending:
        with results_path.open("a" if args.resume else "w", encoding="utf-8", newline="\n") as out:
            if args.workers <= 1:
                iterator = (
                    audit_task(task, str(baseline_path), str(repo_cache), gold_patches.get(task["instance_id"], ""))
                    for task in pending
                )
                for entry in iterator:
                    out.write(json.dumps(entry, ensure_ascii=False) + "\n")
                    out.flush()
                    results.append(entry)
                    print(f"[{len(results)}/{len(pending)}] {entry['instance_id']}", flush=True)
            else:
                with ProcessPoolExecutor(max_workers=args.workers) as pool:
                    futures = {
                        pool.submit(
                            audit_task,
                            task,
                            str(baseline_path),
                            str(repo_cache),
                            gold_patches.get(task["instance_id"], ""),
                        ): task
                        for task in pending
                    }
                    for done, future in enumerate(as_completed(futures), 1):
                        entry = future.result()
                        out.write(json.dumps(entry, ensure_ascii=False) + "\n")
                        out.flush()
                        results.append(entry)
                        print(
                            f"[{done}/{len(pending)}] {entry['instance_id']}: "
                            f"error={entry.get('error', 'none')}",
                            flush=True,
                        )
    if results_path.exists():
        for line in results_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                results.append(json.loads(line))
    by_id = {r["instance_id"]: r for r in results}
    ordered = [by_id[task["instance_id"]] for task in tasks if task["instance_id"] in by_id]

    report = {
        "schema_version": "fides-context-visibility-v1",
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "head": head,
        "baseline_commit": baseline,
        "config": {
            "numbered": True,
            "max_files": inspect.signature(rc.GitRepositoryReader.context).parameters["max_files"].default,
            "max_chars": inspect.signature(rc.GitRepositoryReader.context).parameters["max_chars"].default,
            "relevance": True,
            "max_metadata_files": rc.MAX_METADATA_FILES,
        },
        "gold_source": "data/SWE-bench_Verified.jsonl",
        "manifests": [path.name for path in manifests],
        "task_count": len(tasks),
        "current": aggregate(ordered, "current"),
        "baseline": aggregate(ordered, "baseline"),
        "tasks": ordered,
    }
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print("CURRENT", json.dumps(report["current"], ensure_ascii=False))
    print("BASELINE", json.dumps(report["baseline"], ensure_ascii=False))
    print("REPORT", args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
