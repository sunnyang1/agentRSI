import argparse
import ast
import io
import json
import math
import re
import subprocess
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("adl_lite", "experiments")


def tokens(text: str) -> list[str]:
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    words = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", words)
    return words.lower().replace("_", " ").replace("/", " ").split()


@dataclass
class Index:
    files: dict[str, list[str]]
    implementations: set[str]
    definitions: dict[str, str]


def index(sources: Iterable[tuple[str, bytes]], excluded: set[str]) -> Index:
    files = {}
    implementations = set()
    definitions: dict[str, list[str]] = defaultdict(list)
    for path, source in sources:
        if path in excluded:
            continue
        files[path] = tokens(path.removesuffix(".py"))
        for node in ast.parse(source, filename=path).body:
            if not isinstance(node, ast.ImportFrom):
                implementations.add(path)
            if isinstance(
                node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ) and not node.name.startswith("_"):
                definitions[node.name].append(path)
    return Index(files, implementations, {k: v[0] for k, v in definitions.items() if len(v) == 1})


def hits(data: Index, queries: set[str], paths: set[str]) -> dict[str, int]:
    docs = {p: Counter(data.files[p]) for p in paths}
    df = Counter(term for doc in docs.values() for term in doc)
    size = len(docs)
    average = sum(doc.total() for doc in docs.values()) / size
    weights = {term: math.log((size + 1) / (count + 0.5)) for term, count in df.items()}
    totals = {1: 0, 5: 0, 8: 0}
    for name in sorted(queries):
        terms = set(tokens(name))
        scores = []
        for path, doc in docs.items():
            norm = 1.2 * (0.25 + 0.75 * doc.total() / average)
            score = sum(
                weights[t] * doc[t] * 2.2 / (doc[t] + norm) for t in sorted(terms & doc.keys())
            )
            if score:
                scores.append((-score, path))
        ranking = [path for _, path in sorted(scores)]
        for k in totals:
            totals[k] += data.definitions[name] in ranking[:k]
    return {f"top_{k}": value for k, value in totals.items()}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    parser.add_argument("--exclude", action="append", default=[])
    args = parser.parse_args()
    excluded = set(args.exclude)
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{args.base}^{{commit}}"],
        cwd=ROOT,
        text=True,
    ).strip()
    archive = subprocess.check_output(
        ["git", "archive", "--format=zip", commit, *PACKAGES], cwd=ROOT
    )
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        before = index(
            ((p, source.read(p)) for p in source.namelist() if p.endswith(".py")), excluded
        )
    after = index(
        (
            (p.relative_to(ROOT).as_posix(), p.read_bytes())
            for package in PACKAGES
            for p in (ROOT / package).rglob("*.py")
        ),
        excluded,
    )
    queries = before.definitions.keys() & after.definitions.keys()
    print(json.dumps({"base": commit, "queries": len(queries), "excluded": sorted(excluded)}))
    for label, data in (("before", before), ("after", after)):
        print(
            json.dumps(
                {
                    "tree": label,
                    "all": hits(data, queries, set(data.files)),
                    "filtered": hits(data, queries, data.implementations),
                }
            )
        )


if __name__ == "__main__":
    main()
