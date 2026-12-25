from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ("adl_lite", "experiments", "scripts", "tests", "examples", "case_study")
THREAD = re.compile(r"_(main|worker|render)_thread$")
HOT_IMPORTS = {
    "__future__",
    "collections",
    "copy",
    "dataclasses",
    "datetime",
    "enum",
    "functools",
    "hashlib",
    "itertools",
    "json",
    "math",
    "operator",
    "pydantic",
    "re",
    "typing",
    "uuid",
}


def module_name(path: Path) -> str:
    return ".".join(path.with_suffix("").parts).removesuffix(".__init__")


def imported_names(tree: ast.Module, package: str) -> Iterator[str]:
    dynamic = {"__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            yield base
            for alias in node.names:
                if base in {"importlib", "builtins"} and alias.name in {
                    "import_module",
                    "__import__",
                }:
                    dynamic.add(alias.asname or alias.name)
                yield f"{base}.{alias.name}"
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        target = call.func
        if (isinstance(target, ast.Name) and target.id in dynamic) or (
            isinstance(target, ast.Attribute) and target.attr in {"import_module", "__import__"}
        ):
            arg = call.args[0] if call.args else None
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                yield resolve_name(arg.value, package)
            else:
                yield "<dynamic import>"


def path_errors(path: Path, tree: ast.Module, imports: set[str]) -> Iterator[str]:
    for part in path.with_suffix("").parts:
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", part):
            yield f"{path}: use snake_case paths"
    if path.parts[0] == "adl_lite":
        for name in imports:
            if name.split(".")[0] in {"tests", "experiments", "scripts"}:
                yield f"{path}: production code cannot import {name}"
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"eval", "exec"}
            ):
                yield f"{path}:{node.lineno}: dynamic evaluation is forbidden"
    if not path.stem.endswith("_hot"):
        return
    for name in imports:
        if name.split(".")[0] not in HOT_IMPORTS:
            yield f"{path}: non-compute import in hot path: {name}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func).split(".")[-1]
            if name in {
                "open",
                "print",
                "input",
                "sleep",
                "read_text",
                "write_text",
                "read_bytes",
                "write_bytes",
            }:
                yield f"{path}:{node.lineno}: blocking operation {name} in hot path"
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            params = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
            if not node.returns or any(
                p and p.arg not in {"self", "cls"} and not p.annotation for p in params
            ):
                yield f"{path}:{node.lineno}: hot functions require type annotations"


def thread_errors(modules: dict[str, Path], graph: dict[str, set[str]]) -> Iterator[str]:
    for source, path in modules.items():
        role = THREAD.search(path.stem)
        if not role:
            continue
        queue: deque[tuple[str, ...]] = deque([(source,)])
        seen = {source}
        while queue:
            chain = queue.popleft()
            for target in sorted(graph[chain[-1]] - seen):
                seen.add(target)
                other = THREAD.search(target)
                if target not in modules or (other and role[1] != other[1]):
                    yield "thread boundary: " + " -> ".join((*chain, target))
                else:
                    queue.append((*chain, target))


@dataclass
class Project:
    files: dict[str, Path]
    imports: dict[str, set[str]]
    definitions: dict[str, list[str]]
    errors: list[str]

    @classmethod
    def scan(cls, root: Path, paths: Iterable[Path]) -> Project:
        modules = {module_name(path): path for path in paths}
        graph: dict[str, set[str]] = {}
        direct: dict[str, set[str]] = {}
        definitions: dict[str, list[str]] = defaultdict(list)
        errors: list[str] = []
        for name, path in modules.items():
            tree = ast.parse((root / path).read_text(encoding="utf-8-sig"), filename=str(path))
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    definitions[node.name].append(f"{path.as_posix()}:{node.lineno}")
            imports = set(imported_names(tree, ".".join(path.parent.parts)))
            errors.extend(path_errors(path, tree, imports))
            deps = graph[name] = set()
            for target in imports:
                if target == "<dynamic import>":
                    deps.add(target)
                parts = target.split(".")
                for i in range(1, len(parts) + 1):
                    parent = ".".join(parts[:i])
                    if parent in modules:
                        deps.add(parent)
            direct[name] = {dep for dep in imports & modules.keys() if dep != name}
        errors.extend(thread_errors(modules, graph))
        return cls(modules, direct, dict(definitions), sorted(set(errors)))

    def impact(self, path: Path, limit: int) -> dict[str, object]:
        source = module_name(path)
        if self.files.get(source) != path:
            raise ValueError(f"not an indexed Python file: {path}")
        reverse: dict[str, set[str]] = defaultdict(set)
        for name, targets in self.imports.items():
            for target in targets:
                reverse[target].add(name)
        queue = deque([source])
        seen = {source}
        terms = set(path.stem.split("_")) - {"thread", "hot", "main", "worker", "render"}
        tests: list[tuple[int, int, str]] = []
        distance = {source: 0}
        while queue:
            name = queue.popleft()
            for caller in sorted(reverse[name] - seen):
                seen.add(caller)
                distance[caller] = distance[name] + 1
                file = self.files[caller]
                if file.name.startswith("test_"):
                    overlap = len(terms.intersection(file.stem.split("_")))
                    tests.append((distance[caller], -overlap, file.as_posix()))
                else:
                    queue.append(caller)
        return {
            "file": path.as_posix(),
            "imports": [self.files[n].as_posix() for n in sorted(self.imports[source])[:limit]],
            "imported_by": [self.files[n].as_posix() for n in sorted(reverse[source])[:limit]],
            "related_test_files": len(tests),
            "suggested_tests": [name for _, _, name in sorted(tests)[:limit]],
        }


def main() -> int:
    parser = argparse.ArgumentParser()
    query = parser.add_mutually_exclusive_group()
    query.add_argument("--impact", type=Path)
    query.add_argument("--find", help="Locate a top-level class or function definition")
    parser.add_argument("--limit", type=int, default=5)
    args = parser.parse_args()
    paths = (p.relative_to(ROOT) for source in SOURCES for p in (ROOT / source).rglob("*.py"))
    project = Project.scan(ROOT, paths)
    if args.find:
        locations = project.definitions.get(args.find, [])
        if not locations:
            parser.error(f"no definition found for {args.find}")
        for location in sorted(locations):
            print(location)
    if args.impact:
        if args.limit < 1:
            parser.error("--limit must be positive")
        try:
            path = (ROOT / args.impact).resolve().relative_to(ROOT)
            print(json.dumps(project.impact(path, args.limit), indent=2))
        except ValueError as exc:
            parser.error(str(exc))
    for error in project.errors:
        print(error, file=sys.stderr)
    return int(bool(project.errors))


if __name__ == "__main__":
    raise SystemExit(main())
