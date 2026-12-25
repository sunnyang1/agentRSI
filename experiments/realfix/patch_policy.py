"""Deterministic normalization of model-generated unified diffs.

Small models routinely emit a diff whose ``@@`` header counts do not match the
body ("Hunk is shorter than expected"). The previous extractor trusted those
counts and truncated the patch while reading it, so a single miscount turned an
otherwise usable repair into an unparsable candidate. This module separates the
two concerns:

* extraction is tolerant: it follows the diff grammar, not the declared counts;
* hunk headers are then recomputed from the actual body lines.

Nothing here applies a patch or executes repository code; the result is only a
well-formed candidate for the applicability gate.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from unidiff import PatchSet
from unidiff.errors import UnidiffParseError

DIFF_START = "diff --git "
HUNK_HEADER = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@"
)
_METADATA_PREFIXES = (
    "index ",
    "old mode ",
    "new mode ",
    "new file mode ",
    "deleted file mode ",
    "copy from ",
    "copy to ",
    "rename from ",
    "rename to ",
    "similarity index ",
    "dissimilarity index ",
    "--- ",
    "+++ ",
    "Binary files ",
)
_NO_NEWLINE = "\\ No newline at end of file"
_PROTECTED_COMPONENTS = {"test", "tests", ".github", "eval", "evaluation", "governance"}
_PROTECTED_NAMES = {"eval.sh", "swebench.yaml", "swebench.yml"}
_BODY_PREFIXES = (" ", "+", "-", "\\")


class PatchFormatError(ValueError):
    """The candidate is not a unified diff that can be submitted."""


def _next_is_diff(lines: list[str], index: int) -> bool:
    """Whether the line after ``index`` continues a patch (used for blank lines)."""
    if index + 1 >= len(lines):
        return False
    following = lines[index + 1]
    return following.startswith((*_BODY_PREFIXES, "@@ ", DIFF_START, *_METADATA_PREFIXES))


def _diff_start(lines: list[str]) -> int | None:
    """First line of a Git diff, with or without the ``diff --git`` header."""
    for index, line in enumerate(lines):
        if line.startswith(DIFF_START):
            return index
    for index in range(len(lines) - 1):
        if lines[index].startswith("--- ") and lines[index + 1].startswith("+++ "):
            return index
    return None


def extract_diff(text: str) -> str:
    """Return the first unified diff, tolerating wrong hunk counts.

    Accepts both ``diff --git`` patches and bare ``---``/``+++`` patches that
    small models often emit. The scan stops at a closing code fence, at prose, or
    at an empty line that is not followed by more diff content. Body lines are
    kept even when the header claims a shorter or longer hunk;
    :func:`repair_hunk_headers` fixes the counts.
    """
    if not text:
        return ""
    lines = text.splitlines()
    start = _diff_start(lines)
    if start is None:
        return ""

    extracted = [lines[start]]
    in_hunk = False
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line.strip() == "```":
            break
        if line.startswith(DIFF_START):
            extracted.append(line)
            in_hunk = False
            continue
        if HUNK_HEADER.match(line):
            extracted.append(line)
            in_hunk = True
            continue
        if in_hunk:
            if line.startswith(_NO_NEWLINE):
                extracted.append(line)
                continue
            if line.startswith(_BODY_PREFIXES):
                extracted.append(line)
                continue
            if line == "" and _next_is_diff(lines, index):
                extracted.append(" ")
                continue
            break
        if line.startswith(_METADATA_PREFIXES) or line.startswith(_NO_NEWLINE):
            extracted.append(line)
            continue
        if line == "" and _next_is_diff(lines, index):
            extracted.append(line)
            continue
        break

    if len(extracted) == 1:
        return ""
    return "\n".join(extracted).rstrip("\n") + "\n"


def _hunk_body(lines: list[str], start: int) -> tuple[list[str], int]:
    """Collect one hunk body; empty lines are context only when the patch continues."""
    body: list[str] = []
    index = start
    while index < len(lines):
        line = lines[index]
        if line.startswith("@@ ") or line.startswith(DIFF_START):
            break
        if line.startswith(_NO_NEWLINE):
            body.append(line)
            index += 1
            continue
        if line.startswith((" ", "+", "-")):
            body.append(line)
            index += 1
            continue
        if line == "" and _next_is_diff(lines, index):
            body.append(" ")
            index += 1
            continue
        break
    return body, index


def repair_hunk_headers(patch: str) -> tuple[str, int]:
    """Recompute every ``@@`` count from the body. Returns ``(patch, repairs)``."""
    lines = patch.splitlines()
    output: list[str] = []
    repairs = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        header = HUNK_HEADER.match(line)
        if header is None:
            output.append(line)
            index += 1
            continue
        body, end = _hunk_body(lines, index + 1)
        old_count = sum(1 for entry in body if entry[:1] in {" ", "-"})
        new_count = sum(1 for entry in body if entry[:1] in {" ", "+"})
        declared_old = int(header.group("old_count")) if header.group("old_count") else 1
        declared_new = int(header.group("new_count")) if header.group("new_count") else 1
        suffix = line[header.end() :]
        if old_count == declared_old and new_count == declared_new:
            repaired = line
        else:
            repaired = (
                f"@@ -{header.group('old_start')},{old_count} "
                f"+{header.group('new_start')},{new_count} @@{suffix}"
            )
            repairs += 1
        output.append(repaired)
        output.extend(body)
        index = end
    return "\n".join(output).rstrip("\n") + "\n", repairs


def normalize_patch(text: str) -> str:
    """Extract the first diff and make its hunk headers consistent with its body."""
    extracted = extract_diff(text)
    if not extracted:
        return ""
    normalized, _ = repair_hunk_headers(extracted)
    return normalized


def changed_paths(patch: str) -> list[str]:
    """Repository-relative paths touched by a normalized patch."""
    try:
        parsed = PatchSet(patch)
    except UnidiffParseError as exc:
        raise PatchFormatError(f"invalid unified diff: {exc}") from exc
    paths = sorted({item.path for item in parsed if item.path})
    if not paths:
        raise PatchFormatError("patch does not touch any file")
    if not any(len(item) > 0 for item in parsed):
        raise PatchFormatError("patch contains no hunks")
    return paths


def path_is_protected(path: str) -> bool:
    """Whether a repository-relative path is inside an evaluation-protected area."""
    candidate = PurePosixPath(path.replace("\\", "/"))
    if candidate.is_absolute() or ".." in candidate.parts:
        return True
    if any(part.lower() in _PROTECTED_COMPONENTS for part in candidate.parts[:-1]):
        return True
    return candidate.name.lower() in _PROTECTED_NAMES


def protected_paths(patch: str) -> list[str]:
    """Paths that touch evaluation, tests, or governance controls."""
    return [path for path in changed_paths(patch) if path_is_protected(path)]


__all__ = [
    "PatchFormatError",
    "changed_paths",
    "extract_diff",
    "normalize_patch",
    "path_is_protected",
    "protected_paths",
    "repair_hunk_headers",
]
