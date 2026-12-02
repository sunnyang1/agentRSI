"""Shared Git fixtures for RealFix applicability tests (not collected by pytest)."""

from __future__ import annotations

import subprocess
from pathlib import Path

VALID_PATCH = (
    "diff --git a/src/parser.py b/src/parser.py\n"
    "--- a/src/parser.py\n"
    "+++ b/src/parser.py\n"
    "@@ -1,4 +1,4 @@\n"
    '-VALUE = "old"\n'
    '+VALUE = "new"\n'
    " \n"
    " def parse(text):\n"
    "     return text\n"
)

WRONG_CONTEXT_PATCH = VALID_PATCH.replace(" def parse(text):", " def parse(value):")

MISSING_PATH_PATCH = (
    "diff --git a/src/missing.py b/src/missing.py\n"
    "--- a/src/missing.py\n"
    "+++ b/src/missing.py\n"
    "@@ -1,2 +1,2 @@\n"
    "-VALUE = 1\n"
    "+VALUE = 2\n"
    " \n"
)

PROTECTED_PATCH = (
    "diff --git a/tests/test_parser.py b/tests/test_parser.py\n"
    "--- a/tests/test_parser.py\n"
    "+++ b/tests/test_parser.py\n"
    "@@ -1,2 +1,2 @@\n"
    "-def test_ok():\n"
    "-    assert True\n"
    "+def test_ok():\n"
    "+    assert 1 == 1\n"
)


def git(repository: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return completed.stdout


def make_repository(tmp_path: Path) -> tuple[Path, str]:
    """Create a small repository with one source file and one test file."""
    repository = tmp_path / "repo"
    (repository / "src").mkdir(parents=True)
    (repository / "tests").mkdir(parents=True)
    (repository / "src" / "parser.py").write_text(
        'VALUE = "old"\n\ndef parse(text):\n    return text\n', encoding="utf-8"
    )
    (repository / "tests" / "test_parser.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(repository)],
        capture_output=True,
        text=True,
        check=True,
    )
    git(repository, "config", "user.email", "realfix@example.invalid")
    git(repository, "config", "user.name", "RealFix Test")
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "base")
    return repository, git(repository, "rev-parse", "HEAD").strip()


__all__ = [
    "MISSING_PATH_PATCH",
    "PROTECTED_PATCH",
    "VALID_PATCH",
    "WRONG_CONTEXT_PATCH",
    "git",
    "make_repository",
]
