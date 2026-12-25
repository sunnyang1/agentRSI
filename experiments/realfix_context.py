"""Read-only source context and patch extraction for the minimal RealFix scaffold.

Only official problem statements and blobs from an explicitly validated base commit
are exposed here. This module never checks out a revision, applies a patch, reads a
gold/test patch, or executes repository code or tests. Git is used through the CLI
so a caller can supply either an ordinary repository or a blobless partial clone.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_SOURCE_FILE_BYTES = 256 * 1024
PARTIAL_CLONE_TIMEOUT_SECONDS = 1800
CLONE_ATTEMPTS = 3
BLOB_READ_ATTEMPTS = 3
# Project metadata is useful orientation, but it must never consume the whole
# file budget: code-edit tasks need the remaining slots for editable sources.
# Only the single most orienting file (the README) is promoted ahead of code;
# further metadata (pyproject/setup files) still reaches the model through the
# lower-priority "other" tier when slots remain.
MAX_METADATA_FILES = 1
# Relevance ranking: surface files the problem statement actually talks about
# instead of relying on lexical order (which puts CI scripts and Makefiles
# ahead of the library code a code-edit task must change).
_RELEVANCE_TOKEN = re.compile(r"[a-z_][a-z0-9_]{3,}")
_BACKTICK = re.compile(r"`([^`\n]{1,120})`")
_RELEVANCE_STOP_WORDS = frozenset(
    """the and for with this that from are was were has have not but you its our their
    been would should could there here when what which about after before into than
    then also only some any all can will use using used does did how why get got one
    two more most very out up down over under code line file files version information
    following please want need like make made way work works working issue problem
    expected actual outcome behavior example examples impossible unable error errors
    exception traceback python shell http https www com org net github docs doc
    documentation result results return returns value values type types name names
    test tests case cases both each other same such while because during since until
    against among between within without upon onto does successful success response
    answer align aligned fig plot axes label labels figure figsize""".split()
)
_BACKTICK_WEIGHT = 3.0
_PATH_BONUS_WEIGHT = 2.0
_MAX_RELEVANCE_DF_RATIO = 0.5  # tokens in >50% of files are too generic to help

_DIFF_START = "diff --git "
_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_PATH_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./@+-]*")
_REPOSITORY_NAME = re.compile(
    r"^(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,38}))/"
    r"(?P<name>[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,99}))$"
)
_DIFF_METADATA_PREFIXES = (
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
_SOURCE_SUFFIXES = {
    ".bash",
    ".c",
    ".cc",
    ".cfg",
    ".clj",
    ".cljs",
    ".cpp",
    ".cs",
    ".css",
    ".cxx",
    ".dart",
    ".ex",
    ".exs",
    ".go",
    ".graphql",
    ".groovy",
    ".h",
    ".hh",
    ".hpp",
    ".hs",
    ".htm",
    ".html",
    ".ini",
    ".java",
    ".js",
    ".json",
    ".jsx",
    ".kt",
    ".kts",
    ".lua",
    ".md",
    ".php",
    ".pl",
    ".proto",
    ".py",
    ".r",
    ".rb",
    ".rs",
    ".rst",
    ".scala",
    ".scss",
    ".sh",
    ".sql",
    ".svelte",
    ".swift",
    ".tex",
    ".toml",
    ".ts",
    ".tsx",
    ".txt",
    ".vue",
    ".xml",
    ".yaml",
    ".yml",
}
_SOURCE_NAMES = {"dockerfile", "makefile", "rakefile"}

# Programming-language suffixes: files the model can edit. Prose suffixes are
# documentation, not code. Everything else in _SOURCE_SUFFIXES (config/data
# formats such as .json/.yaml/.toml) sits between the two tiers.
_CODE_SUFFIXES = {
    ".bash",
    ".c",
    ".cc",
    ".clj",
    ".cljs",
    ".cpp",
    ".cs",
    ".css",
    ".cxx",
    ".dart",
    ".ex",
    ".exs",
    ".go",
    ".graphql",
    ".groovy",
    ".h",
    ".hh",
    ".hpp",
    ".hs",
    ".java",
    ".js",
    ".jsx",
    ".kt",
    ".kts",
    ".lua",
    ".php",
    ".pl",
    ".proto",
    ".py",
    ".r",
    ".rb",
    ".rs",
    ".scala",
    ".scss",
    ".sh",
    ".sql",
    ".svelte",
    ".swift",
    ".ts",
    ".tsx",
    ".vue",
}
_PROSE_SUFFIXES = {".htm", ".html", ".md", ".rst", ".tex", ".txt"}


class RealFixContextError(ValueError):
    """Raised for invalid RealFix context requests or failed Git operations."""


def _hunk_size(match: re.Match[str]) -> tuple[int, int]:
    old_count = int(match.group(2)) if match.group(2) is not None else 1
    new_count = int(match.group(4)) if match.group(4) is not None else 1
    return old_count, new_count


def extract_unified_diff(text: str) -> str:
    """Return the first unified Git diff, without surrounding model commentary.

    Both fenced and bare responses are accepted. Consecutive ``diff --git`` file
    sections are retained as one patch, while prose after the patch is discarded.
    The returned non-empty patch always ends in exactly one newline.
    """
    if not text:
        return ""
    lines = text.splitlines()
    start = next((index for index, line in enumerate(lines) if line.startswith(_DIFF_START)), None)
    if start is None:
        return ""

    extracted = [lines[start]]
    old_remaining = 0
    new_remaining = 0
    in_hunk = False

    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line.strip() == "```" and not in_hunk:
            break

        if in_hunk and (old_remaining > 0 or new_remaining > 0):
            if line.startswith("\\ No newline at end of file"):
                extracted.append(line)
                continue
            if line.startswith(" "):
                old_remaining = max(0, old_remaining - 1)
                new_remaining = max(0, new_remaining - 1)
            elif line.startswith("-"):
                old_remaining = max(0, old_remaining - 1)
            elif line.startswith("+"):
                new_remaining = max(0, new_remaining - 1)
            elif line == "":
                # Tolerate models that emit an empty context line without the
                # otherwise mandatory leading space.
                old_remaining = max(0, old_remaining - 1)
                new_remaining = max(0, new_remaining - 1)
            else:
                break
            extracted.append(line)
            continue

        in_hunk = False
        if line.startswith(_DIFF_START):
            extracted.append(line)
            continue
        hunk = _HUNK_HEADER.match(line)
        if hunk:
            extracted.append(line)
            old_remaining, new_remaining = _hunk_size(hunk)
            in_hunk = old_remaining > 0 or new_remaining > 0
            continue
        if line.startswith(_DIFF_METADATA_PREFIXES) or line.startswith(
            "\\ No newline at end of file"
        ):
            extracted.append(line)
            continue
        if line == "" and index + 1 < len(lines) and lines[index + 1].startswith(_DIFF_START):
            extracted.append(line)
            continue
        break

    return "\n".join(extracted).rstrip("\n") + "\n"


@dataclass(frozen=True)
class _Blob:
    path: str
    object_id: str
    size: int


def _git_command(arguments: list[str]) -> list[str]:
    # A nonexistent hooks path and disabled fsmonitor prevent Git from invoking
    # repository-provided helpers. GIT_OPTIONAL_LOCKS avoids incidental index writes.
    return [
        "git",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.fsmonitor=false",
        *arguments,
    ]


def _run_git(
    arguments: list[str],
    *,
    repository: Path | None = None,
    timeout: float = 300,
    no_lazy_fetch: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    command_arguments = list(arguments)
    if repository is not None:
        command_arguments = ["-C", str(repository), *command_arguments]
    environment = os.environ.copy()
    environment.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    if no_lazy_fetch:
        environment["GIT_NO_LAZY_FETCH"] = "1"
    try:
        return subprocess.run(
            _git_command(command_arguments),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RealFixContextError(f"Git operation failed: {exc}") from exc


def _git_error(result: subprocess.CompletedProcess[bytes]) -> str:
    return result.stderr.decode("utf-8", errors="replace").strip()[-1000:]


def _validate_revision(base_commit: str) -> str:
    if not isinstance(base_commit, str) or not base_commit.strip():
        raise RealFixContextError("base_commit must be a non-empty string")
    revision = base_commit.strip()
    if revision.startswith("-") or any(character in revision for character in "\0\r\n"):
        raise RealFixContextError("base_commit is not a safe Git revision")
    return revision


def _commit_exists(repository: Path, base_commit: str) -> bool:
    result = _run_git(
        ["cat-file", "-e", f"{base_commit}^{{commit}}"],
        repository=repository,
        timeout=PARTIAL_CLONE_TIMEOUT_SECONDS,
        no_lazy_fetch=True,
    )
    return result.returncode == 0


def _require_commit(repository: Path, base_commit: str) -> None:
    result = _run_git(
        ["cat-file", "-e", f"{base_commit}^{{commit}}"],
        repository=repository,
        timeout=PARTIAL_CLONE_TIMEOUT_SECONDS,
        no_lazy_fetch=True,
    )
    if result.returncode != 0:
        raise RealFixContextError(
            f"base_commit {base_commit!r} is not a commit in {repository}: {_git_error(result)}"
        )


def _is_test_path(path: str) -> bool:
    return any(part.lower() in {"test", "tests"} for part in PurePosixPath(path).parts[:-1])


def _is_source_path(path: str) -> bool:
    source_path = PurePosixPath(path)
    return (
        source_path.suffix.lower() in _SOURCE_SUFFIXES or source_path.name.lower() in _SOURCE_NAMES
    )


def _is_code_path(path: str) -> bool:
    code_path = PurePosixPath(path)
    return code_path.suffix.lower() in _CODE_SUFFIXES or code_path.name.lower() in _SOURCE_NAMES


def _is_prose_path(path: str) -> bool:
    return PurePosixPath(path).suffix.lower() in _PROSE_SUFFIXES


def _documentation_rank(path: str) -> tuple[int, str] | None:
    """Rank project-level metadata files that orient a code-edit task.

    Only files at the repository root count as project metadata. Nested files
    (e.g. ``doc/devel/README.rst``) are documentation that belongs in the prose
    tier; classifying them as rank-0 metadata would let dozens of nested
    READMEs consume the whole file budget before any editable code is seen.
    """
    if "/" in path:
        return None
    name = PurePosixPath(path).name.lower()
    if name == "readme" or name.startswith("readme."):
        rank = 0
    elif name == "pyproject.toml":
        rank = 1
    elif name in {"setup.py", "setup.cfg"}:
        rank = 2
    elif name.startswith("requirements") and PurePosixPath(name).suffix in {".in", ".txt"}:
        rank = 3
    elif name in {"tox.ini", "manifest.in", "package.json", "cargo.toml", "go.mod"}:
        rank = 4
    else:
        return None
    return rank, path


def _mentioned_blobs(problem_statement: str, blobs: dict[str, _Blob]) -> list[_Blob]:
    mentioned: list[_Blob] = []
    seen: set[str] = set()
    for match in _PATH_TOKEN.finditer(problem_statement):
        token = match.group(0).rstrip("./")
        if token in blobs and token not in seen:
            mentioned.append(blobs[token])
            seen.add(token)
    return mentioned


def _relevance_terms(problem_statement: str) -> tuple[set[str], set[str]]:
    """Return (all identifier tokens, backtick-emphasised tokens).

    Backticks in an issue usually name a specific symbol, method or file the
    reporter is referring to, so they are stronger relevance signals than the
    surrounding prose.
    """
    lowered = problem_statement.lower()
    all_tokens = {
        token for token in _RELEVANCE_TOKEN.findall(lowered) if token not in _RELEVANCE_STOP_WORDS
    }
    emphasised: set[str] = set()
    for span in _BACKTICK.findall(problem_statement):
        for token in _RELEVANCE_TOKEN.findall(span.lower()):
            if token not in _RELEVANCE_STOP_WORDS:
                emphasised.add(token)
    return all_tokens, emphasised


def _grep_files_with_term(
    repository: Path, revision: str, term: str, suffix: str, timeout: float
) -> set[str]:
    """List source paths whose blob at ``revision`` contains ``term``.

    Uses a narrow ``*.suffix`` pathspec so the command line stays short even for
    very large repositories and no blob contents are read into Python.
    """
    try:
        result = _run_git(
            ["grep", "-l", "-i", "-F", term, revision, "--", f"*{suffix}"],
            repository=repository,
            timeout=timeout,
        )
    except RealFixContextError:
        # A single term timing out on a very large repository (e.g. django) must
        # not abort the whole context build. Treat it as "no matches for this
        # term"; other terms still contribute and ranking degrades gracefully.
        return set()
    if result.returncode != 0:
        return set()
    paths: set[str] = set()
    for raw_line in result.stdout.splitlines():
        line = raw_line.decode("utf-8", errors="replace")
        # git grep -l on a tree prints "<tree>:<path>"; a worktree grep prints
        # just "<path>". Accept both forms.
        path = line.split(":", 1)[-1] if ":" in line else line
        paths.add(path)
    return paths


def _rank_code_by_relevance(
    blobs: list[_Blob],
    problem_statement: str,
    *,
    repository: Path,
    revision: str,
    timeout: float = 300,
    suffixes: tuple[str, ...] = (".py",),
) -> list[_Blob]:
    """Order code blobs by how strongly their contents relate to the issue.

    Score is the sum of IDF-weighted term hits; a term inside backticks counts
    more, and a term appearing in the file path counts more as well. Terms that
    occur in more than ``_MAX_RELEVANCE_DF_RATIO`` of the candidate files are
    discarded as too generic. Ties break on path so the result is deterministic.
    Files with no signal keep their original (lexical) order at the end.
    """
    if not blobs:
        return blobs
    all_terms, emphasised = _relevance_terms(problem_statement)
    terms = all_terms | emphasised
    if not terms:
        return blobs

    scores: defaultdict[str, float] = defaultdict(float)
    for suffix in suffixes:
        candidates = [blob for blob in blobs if blob.path.lower().endswith(suffix)]
        if not candidates:
            continue
        by_path = {blob.path for blob in candidates}
        total = len(candidates)
        for term in sorted(terms):
            matched = _grep_files_with_term(repository, revision, term, suffix, timeout) & by_path
            if not matched or len(matched) > total * _MAX_RELEVANCE_DF_RATIO:
                continue
            idf = math.log((total + 1) / (len(matched) + 1)) + 1.0
            weight = idf * (_BACKTICK_WEIGHT if term in emphasised else 1.0)
            for path in matched:
                scores[path] += weight
                normalised = path.lower().replace("_", "").replace("/", "")
                if term in normalised:
                    scores[path] += weight * _PATH_BONUS_WEIGHT

    ranked = sorted(blobs, key=lambda blob: (-scores.get(blob.path, 0.0), blob.path))
    return ranked


def _decode_text(data: bytes) -> str | None:
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


# Numbered rendering (scaffold v3): a truncated file keeps its head plus
# relevance windows around lines matching the problem statement, so the model
# can see the region it must edit instead of only the file's head. Omitted
# ranges are marked inline and line numbers always stay true to the base
# commit, so a partial file can never be mistaken for a complete one.
_NUMBERED_HEAD_LINES = 30
_NUMBERED_WINDOW_RADIUS = 10
# Upper bound on the final truncation note; reserved while selecting windows so
# the note itself can never push the body over budget.
_TRUNCATION_MARKER_RESERVE = 96
# Separator between non-contiguous shown segments; kept in the numbered style
# (6-wide field + " | ") so it reads as structure, not as source code.
_OMITTED_PREFIX = "   ... | "


def _render_numbered_body(
    content: str, body_budget: int, terms: set[str]
) -> tuple[str, bool, int, int]:
    """Render numbered source lines within ``body_budget``.

    Returns ``(body, truncated, shown_lines, total_lines)``. A file that fits
    is rendered whole. A file that does not fit keeps its head plus relevance
    windows around lines matching any of ``terms`` (case-insensitive
    substring); gaps between shown segments are marked with their line ranges,
    and the body ends with a truncation marker stating how many lines were
    shown. The head extends to fill whatever budget the windows did not use,
    so a file with no matching terms renders exactly as much head as the old
    head-only rendering did, plus the marker — the per-file slice is never
    left idle.
    """
    lines = content.splitlines()
    total = len(lines)
    numbered = [f"{index:6d} | {line}\n" for index, line in enumerate(lines, 1)]
    if sum(len(item) for item in numbered) <= body_budget:
        return "".join(numbered), False, total, total

    head_count = min(_NUMBERED_HEAD_LINES, total)
    prefix = [0]
    for item in numbered:
        prefix.append(prefix[-1] + len(item))

    def segment_len(start: int, end: int) -> int:
        return prefix[end] - prefix[start - 1]

    # Candidate windows around term-matching lines beyond the head, merged
    # where they overlap; each keeps the best score of the lines inside it.
    raw: list[tuple[int, int, int]] = []
    for index in range(head_count, total):
        score = sum(1 for term in terms if term in lines[index].lower())
        if score:
            start = max(head_count + 1, index + 1 - _NUMBERED_WINDOW_RADIUS)
            end = min(total, index + 1 + _NUMBERED_WINDOW_RADIUS)
            raw.append((start, end, score))
    raw.sort()
    merged: list[list[int]] = []
    for start, end, score in raw:
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
            merged[-1][2] = max(merged[-1][2], score)
        else:
            merged.append([start, end, score])

    # Accept windows best-score first while they fit; the separator estimate
    # is a generous upper bound, so the exact render can only come in under it.
    chosen: list[tuple[int, int]] = [(1, head_count)]
    used = segment_len(1, head_count)
    for start, end, _score in sorted(merged, key=lambda item: (-item[2], item[0])):
        cost = segment_len(start, end) + 64
        if used + cost + _TRUNCATION_MARKER_RESERVE <= body_budget:
            chosen.append((start, end))
            used += cost
    # P0: never leave per-file budget idle. Extend the head into whatever
    # budget the windows did not use, up to the next shown segment (or the
    # end of the file when no window hit). Without this, a file with no
    # term-matching window renders only its first 30 lines and wastes the
    # rest of its slice, showing the model strictly less than the old
    # head-only rendering did.
    head_limit = min((start for start, _end in chosen[1:]), default=total + 1) - 1
    while (
        head_count < head_limit
        and used + len(numbered[head_count]) + _TRUNCATION_MARKER_RESERVE <= body_budget
    ):
        used += len(numbered[head_count])
        head_count += 1
    chosen[0] = (1, head_count)
    chosen.sort()

    parts: list[str] = []
    shown = 0
    prev_end = 0
    for start, end in chosen:
        if prev_end and start > prev_end + 1:
            parts.append(f"{_OMITTED_PREFIX}[lines {prev_end + 1}-{start - 1} omitted]\n")
        parts.extend(numbered[start - 1 : end])
        shown += end - start + 1
        prev_end = end
    marker = f"[file truncated: showing {shown} of {total} lines]\n"
    # Safety net: never exceed the budget even if an estimate was off. Only
    # numbered lines are dropped, from the last shown segment backwards.
    while parts and len("".join(parts)) + len(marker) > body_budget:
        dropped = parts.pop()
        if dropped.startswith(_OMITTED_PREFIX):
            continue
        shown -= 1
        marker = f"[file truncated: showing {shown} of {total} lines]\n"
    body = "".join(parts) + marker[: max(0, body_budget - len("".join(parts)))]
    return body, True, shown, total


class GitRepositoryReader:
    """Read source blobs at a base commit without modifying the working tree."""

    def __init__(self, repository: Path):
        self.repository = Path(repository)

    def _tree(self, base_commit: str) -> list[_Blob]:
        # Do not request sizes here: ``ls-tree -l`` downloads every missing blob in
        # a blobless clone. ``_read_blob`` enforces the size cap for selected files.
        result = _run_git(
            ["ls-tree", "-r", "-z", "--full-tree", f"{base_commit}^{{tree}}", "--"],
            repository=self.repository,
            timeout=PARTIAL_CLONE_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise RealFixContextError(f"cannot list base tree: {_git_error(result)}")

        blobs: list[_Blob] = []
        for record in result.stdout.split(b"\0"):
            if not record:
                continue
            metadata, separator, raw_path = record.partition(b"\t")
            fields = metadata.split()
            if (
                not separator
                or len(fields) not in {3, 4}
                or fields[1] != b"blob"
                or fields[0] == b"120000"
            ):
                continue
            try:
                size = int(fields[3]) if len(fields) == 4 else -1
                path = raw_path.decode("utf-8")
                object_id = fields[2].decode("ascii")
            except (ValueError, UnicodeDecodeError):
                continue
            if size > MAX_SOURCE_FILE_BYTES or _is_test_path(path):
                continue
            blobs.append(_Blob(path=path, object_id=object_id, size=size))
        return sorted(blobs, key=lambda blob: blob.path)

    def _read_blob(self, blob: _Blob) -> str | None:
        # Promisor/partial clones lazily fetch missing blobs on first read. A
        # transient 502 from GitHub therefore surfaces as a non-zero cat-file;
        # retry a few times before giving up so one flaky fetch cannot abort a
        # whole long-running batch (as happened with psf/requests in held-out).
        last: subprocess.CompletedProcess[bytes] | None = None
        for _ in range(BLOB_READ_ATTEMPTS):
            result = _run_git(["cat-file", "blob", blob.object_id], repository=self.repository)
            if result.returncode == 0:
                if len(result.stdout) > MAX_SOURCE_FILE_BYTES:
                    return None
                return _decode_text(result.stdout)
            last = result
            if (
                "not our ref" in _git_error(result).lower()
                or "missing" in _git_error(result).lower()
            ):
                break  # genuinely absent object, retrying will not help
        assert last is not None
        raise RealFixContextError(f"cannot read {blob.path!r}: {_git_error(last)}")

    def context(
        self,
        base_commit: str,
        problem_statement: str,
        max_files: int = 8,
        max_chars: int = 60000,
        *,
        numbered: bool = False,
        relevance: bool = True,
    ) -> str:
        """Build a bounded prompt containing the issue and base-version source files.

        Explicitly mentioned repository paths come first, then up to
        ``MAX_METADATA_FILES`` root-level project metadata files, then code
        files, then other source files (config/data formats), then prose
        documentation. Only root-level files count as metadata and the metadata
        bucket is capped, so neither dozens of nested READMEs nor a large set of
        root config files can crowd the editable code a code-edit task needs
        out of the file and character budgets.

        Within the code tier, files are ordered by relevance to the problem
        statement (IDF-weighted term hits, with backticked identifiers and
        path matches weighted higher) instead of purely lexically. This keeps
        the source file the issue actually discusses inside the budget on large
        repositories where CI scripts and Makefiles sort ahead of library code.
        Ranking is deterministic (path breaks ties), needs no network access,
        and can be disabled with ``relevance=False``. Test directories,
        symlinks, binary or non-UTF-8 data, and oversized blobs are excluded.

        With ``numbered=True`` a file that does not fit its slice keeps its
        head plus relevance windows around the issue's terms, with omitted
        ranges marked and a truncation note stating how many lines were shown,
        so the model never mistakes a partial file for a complete one.
        """
        revision = _validate_revision(base_commit)
        if not isinstance(problem_statement, str):
            raise RealFixContextError("problem_statement must be a string")
        if isinstance(max_files, bool) or not isinstance(max_files, int) or max_files < 0:
            raise RealFixContextError("max_files must be a non-negative integer")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 0:
            raise RealFixContextError("max_chars must be a non-negative integer")
        _require_commit(self.repository, revision)
        if max_chars == 0:
            return ""

        prefix = (
            f"BASE COMMIT: {revision}\n\n"
            "PROBLEM STATEMENT\n"
            "-----------------\n"
            f"{problem_statement}\n\n"
            "SOURCE CONTEXT (base commit only; tests omitted)\n"
        )
        if max_files == 0:
            return prefix[:max_chars]

        tree = self._tree(revision)
        by_path = {blob.path: blob for blob in tree}
        mentioned = _mentioned_blobs(problem_statement, by_path)
        documentation = sorted(
            (blob for blob in tree if _documentation_rank(blob.path) is not None),
            key=lambda blob: _documentation_rank(blob.path) or (0, ""),
        )[:MAX_METADATA_FILES]
        metadata_paths = {blob.path for blob in documentation}
        code: list[_Blob] = []
        other: list[_Blob] = []
        prose: list[_Blob] = []
        for blob in tree:
            if not _is_source_path(blob.path):
                continue
            # Selected metadata is already in the capped ``documentation`` bucket;
            # do not add it a second time through its suffix-based tier.
            if blob.path in metadata_paths:
                continue
            if _is_code_path(blob.path):
                code.append(blob)
            elif _is_prose_path(blob.path):
                prose.append(blob)
            else:
                other.append(blob)
        if relevance:
            suffixes = tuple(sorted({PurePosixPath(b.path).suffix.lower() for b in code}))
            code = _rank_code_by_relevance(
                code,
                problem_statement,
                repository=self.repository,
                revision=revision,
                suffixes=suffixes,
            )
        candidates: list[_Blob] = []
        seen: set[str] = set()
        for blob in [*mentioned, *documentation, *code, *other, *prose]:
            if blob.path not in seen:
                candidates.append(blob)
                seen.add(blob.path)
        # Terms for relevance windows in numbered rendering (scaffold v3).
        terms, _emphasised = _relevance_terms(problem_statement)

        output = prefix
        included = 0
        # Give every candidate a fair slice of the budget. Without this, the
        # first large file consumes the whole budget, is marked truncated, and
        # forces an early break, so later (often more relevant) files never
        # reach the model at all. The prefix is reserved up front so the total
        # still fits within max_chars.
        allowance = (max_chars - len(prefix)) // max_files
        for blob in candidates:
            if included >= max_files:
                break
            content = self._read_blob(blob)
            if content is None:
                continue
            header = f"\n--- BEGIN FILE: {blob.path} ---\n"
            footer = f"\n--- END FILE: {blob.path} ---\n"
            remaining = max_chars - len(output)
            if remaining <= len(header) + len(footer):
                break
            body_budget = min(allowance, remaining) - len(header) - len(footer)
            if body_budget <= 0:
                break
            if numbered:
                # Line-numbering expands each line by a fixed prefix; budget the
                # rendered form, not the raw source, so a numbered file respects
                # its slice exactly. A file that does not fit keeps its head
                # plus relevance windows around the issue's terms, with omitted
                # ranges marked and a truncation note appended, so the model
                # never mistakes a partial file for a complete one.
                body, _truncated, _shown, _total = _render_numbered_body(
                    content, body_budget, terms
                )
            else:
                truncated = len(content) > body_budget
                if truncated:
                    marker = "\n[file truncated]\n"
                    body = content[: max(0, body_budget - len(marker))] + marker[:body_budget]
                else:
                    body = content
            output += header + body + footer
            included += 1
            # A truncated file no longer ends the loop: the next candidate gets
            # its own slice and can still reach the model.
        return output[:max_chars]


def clone_github_repository(repo: str, base_commit: str, cache_dir: Path) -> Path:
    """Clone a GitHub repository without checkout, fetching the base if necessary.

    ``repo`` must be exactly ``owner/repo``. No working tree is created and no
    repository hooks or code are run. Existing cache entries are reused.
    """
    if not isinstance(repo, str):
        raise RealFixContextError("repo must have the exact owner/repo form")
    match = _REPOSITORY_NAME.fullmatch(repo)
    if match is None or any(part in {".", ".."} for part in repo.split("/")):
        raise RealFixContextError("repo must have the exact owner/repo form")
    revision = _validate_revision(base_commit)

    owner = match.group("owner")
    name = match.group("name")
    cache = Path(cache_dir)
    destination = cache / owner / name
    url = f"https://github.com/{owner}/{name}.git"
    cache_existed = destination.exists()
    if cache_existed:
        if not (destination / ".git").is_dir():
            raise RealFixContextError(f"cache destination is not a Git clone: {destination}")
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        last_clone: subprocess.CompletedProcess[bytes] | None = None
        for _ in range(CLONE_ATTEMPTS):
            cloned = _run_git(
                [
                    "clone",
                    "--no-checkout",
                    "--filter=blob:none",
                    "--",
                    url,
                    str(destination),
                ],
                timeout=PARTIAL_CLONE_TIMEOUT_SECONDS,
            )
            if cloned.returncode == 0:
                break
            last_clone = cloned
            # A partial pack from an interrupted clone is not reusable by the
            # next attempt and must not be mistaken for a valid cache entry.
            shutil.rmtree(destination, ignore_errors=True)
        else:
            assert last_clone is not None
            raise RealFixContextError(f"GitHub clone failed: {_git_error(last_clone)}")

    if cache_existed:
        # Image-saved promisor repositories can have remote.origin.promisor
        # without remote.origin.url; `git remote get-url` may then echo the
        # remote name instead of failing, so inspect the config key directly.
        origin = _run_git(
            ["config", "--get", "remote.origin.url"], repository=destination, timeout=60
        )
        if origin.returncode != 0 or not origin.stdout.strip():
            restored = _run_git(
                ["remote", "add", "origin", url], repository=destination, timeout=60
            )
            if restored.returncode != 0:
                restored = _run_git(
                    ["remote", "set-url", "origin", url], repository=destination, timeout=60
                )
            if restored.returncode != 0:
                raise RealFixContextError(
                    f"could not restore safe origin remote: {_git_error(restored)}"
                )

    if not _commit_exists(destination, revision):
        fetched = _run_git(
            ["fetch", "--no-tags", "--depth=1", "--filter=blob:none", "origin", revision],
            repository=destination,
            timeout=PARTIAL_CLONE_TIMEOUT_SECONDS,
        )
        if fetched.returncode != 0:
            raise RealFixContextError(
                f"could not fetch base_commit {revision!r}: {_git_error(fetched)}"
            )
    _require_commit(destination, revision)
    return destination


__all__ = [
    "GitRepositoryReader",
    "RealFixContextError",
    "clone_github_repository",
    "extract_unified_diff",
]
