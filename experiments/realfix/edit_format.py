"""Structured edit format for RealFix (scaffold v3).

Hunk arithmetic is the least reliable part of small-model output: a single wrong
count or offset turns a semantically correct fix into an unappliable patch. v3
asks the model for structured edits instead, and builds the unified diff itself:

    {"edits": [{"path": "src/parser.py", "start_line": 12, "end_line": 14,
                "new": "replacement text"}]}

Line ranges refer to the 1-based lines shown in the numbered SOURCE CONTEXT.
A legacy search/replace form (``old`` / ``new``) is also accepted. Either way the
scaffold locates the region in the base blob and diffs it, so hunk numbers are
always correct; anything that does not resolve is rejected with actionable
feedback.
"""

from __future__ import annotations

import ast
import difflib
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from experiments.realfix.patch_policy import path_is_protected

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)
_GIT_TIMEOUT_SECONDS = 120


class EditFormatError(ValueError):
    """The response did not contain a usable structured edit."""


@dataclass(frozen=True)
class Edit:
    path: str
    old: str | None = None
    new: str = ""
    replace_all: bool = False
    start_line: int | None = None
    end_line: int | None = None


def _positive_integer(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise EditFormatError(f"edit.{name} must be a positive integer")
    return value


def _coerce_edit(value: object) -> Edit:
    if not isinstance(value, Mapping):
        raise EditFormatError("each edit must be a JSON object")
    path = value.get("path")
    new = value.get("new")
    if not isinstance(path, str) or not path.strip():
        raise EditFormatError("edit.path must be a non-empty string")
    if not isinstance(new, str):
        raise EditFormatError("edit.new must be a string")

    if value.get("start_line") is not None or value.get("end_line") is not None:
        start_line = _positive_integer(value.get("start_line"), "start_line")
        end_line = _positive_integer(value.get("end_line"), "end_line")
        if end_line < start_line:
            raise EditFormatError("edit.end_line must be at least edit.start_line")
        return Edit(
            path=path.strip(),
            new=new,
            start_line=start_line,
            end_line=end_line,
        )

    old = value.get("old")
    if not isinstance(old, str) or not old:
        raise EditFormatError(
            "edit must provide either start_line/end_line or a non-empty old string"
        )
    replace_all = value.get("replace_all", False)
    if not isinstance(replace_all, bool):
        raise EditFormatError("edit.replace_all must be a boolean")
    return Edit(path=path.strip(), old=old, new=new, replace_all=replace_all)


def parse_edits(text: str) -> list[Edit] | None:
    """Return structured edits from a response, or ``None`` if there is no JSON.

    Accepts fenced blocks, a bare object, a list of edits, or ``{"edits": [...]}``.
    A JSON document that is present but shaped incorrectly raises
    :class:`EditFormatError` rather than being silently ignored.
    """
    if not text or not text.strip():
        return None
    chunks = [match.group(1) for match in _FENCE.finditer(text)]
    chunks.append(text)
    for chunk in chunks:
        starts = [index for index in (chunk.find("{"), chunk.find("[")) if index >= 0]
        if not starts:
            continue
        try:
            value, _ = json.JSONDecoder().raw_decode(chunk[min(starts) :])
        except json.JSONDecodeError:
            continue
        if isinstance(value, Mapping):
            edits = value.get("edits")
            if edits is None and {"path", "new"} <= set(value):
                edits = [value]
        else:
            edits = value
        if not isinstance(edits, list):
            raise EditFormatError('expected {"edits": [...]} or a list of edits')
        return [_coerce_edit(item) for item in edits]
    return None


def _git(repository: Path, arguments: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    environment = os.environ.copy()
    environment.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    try:
        return subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "core.fsmonitor=false",
                *arguments,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EditFormatError(f"cannot read the repository: {exc}") from exc


def _base_text(repository: Path, base_commit: str, path: str) -> str:
    if path_is_protected(path):
        raise EditFormatError(f"{path} is a protected evaluation path")
    completed = _git(repository, ["show", f"{base_commit}:{path}"])
    if completed.returncode != 0:
        raise EditFormatError(f"{path} does not exist at the base commit")
    if b"\0" in completed.stdout:
        raise EditFormatError(f"{path} is a binary file")
    try:
        return completed.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EditFormatError(f"{path} is not valid UTF-8") from exc


def _newlines(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def _apply_range(content: str, path: str, edit: Edit) -> str:
    lines = _newlines(content)
    start = edit.start_line
    end = edit.end_line
    assert start is not None and end is not None
    if end > len(lines):
        raise EditFormatError(
            f"line range {start}-{end} is outside {path}, which has {len(lines)} lines"
        )
    replacement = _newlines(edit.new)
    if replacement and not replacement[-1].endswith("\n"):
        replacement[-1] += "\n"
    updated = "".join([*lines[: start - 1], *replacement, *lines[end:]])
    if updated == content:
        raise EditFormatError(f"edits to {path} do not change the file")
    return updated


def _apply_search_replace(content: str, path: str, edits: Sequence[Edit]) -> str:
    updated = content
    for edit in edits:
        assert edit.old is not None
        occurrences = updated.count(edit.old)
        if occurrences == 0:
            raise EditFormatError(
                f"`old` text was not found verbatim in {path}; use start_line/end_line "
                "with the numbered SOURCE CONTEXT instead"
            )
        if occurrences > 1 and not edit.replace_all:
            raise EditFormatError(
                f"`old` text appears {occurrences} times in {path}; include more "
                "surrounding context or use start_line/end_line"
            )
        updated = updated.replace(edit.old, edit.new, -1 if edit.replace_all else 1)
    if updated == content:
        raise EditFormatError(f"edits to {path} do not change the file")
    return updated


def _check_syntax(path: str, content: str) -> None:
    """Reject edits that leave a Python source file syntactically broken.

    Small models occasionally emit a truncated replacement such as ``"    if ("``
    inside an otherwise valid JSON edit. The structured format then faithfully
    applies it and produces a syntactically invalid patch that can never pass
    any test. Validating the *whole* resulting file (not the isolated fragment,
    which is often legitimately incomplete) catches this class of failure and
    lets the runner's feedback loop ask for a corrected edit.
    """
    if not path.endswith(".py"):
        return
    try:
        ast.parse(content)
    except SyntaxError as exc:
        raise EditFormatError(
            f"edits to {path} produce invalid Python syntax at line {exc.lineno}: "
            f"{exc.msg}; return a complete replacement"
        ) from exc


def build_patch(repository: str | Path, base_commit: str, edits: Sequence[Edit]) -> str:
    """Turn structured edits into a unified diff against the base commit."""
    if not edits:
        raise EditFormatError(
            "the response contained no edits; return at least one start_line/end_line edit"
        )
    grouped: dict[str, list[Edit]] = {}
    for edit in edits:
        grouped.setdefault(edit.path, []).append(edit)

    parts: list[str] = []
    for path, path_edits in grouped.items():
        base = _base_text(Path(repository), base_commit, path)
        ranges = [edit for edit in path_edits if edit.start_line is not None]
        searches = [edit for edit in path_edits if edit.start_line is None]
        if ranges and searches:
            raise EditFormatError(f"{path} mixes line-range and search/replace edits")
        if ranges:
            if len(ranges) > 1:
                raise EditFormatError(
                    f"{path} has {len(ranges)} line-range edits; return one range per file"
                )
            updated = _apply_range(base, path, ranges[0])
        else:
            updated = _apply_search_replace(base, path, searches)
        _check_syntax(path, updated)
        diff = list(
            difflib.unified_diff(
                _newlines(base),
                _newlines(updated),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
                n=3,
            )
        )
        if not diff:
            raise EditFormatError(f"edits to {path} produce an empty diff")
        parts.append(f"diff --git a/{path} b/{path}\n")
        parts.extend(diff)
    patch = "".join(parts)
    return patch if patch.endswith("\n") else patch + "\n"


__all__ = ["Edit", "EditFormatError", "build_patch", "parse_edits"]
