"""Read-only source context and patch extraction for the minimal RealFix scaffold.

Only official problem statements and blobs from an explicitly validated base commit
are exposed here. This module never checks out a revision, applies a patch, reads a
gold/test patch, or executes repository code or tests. Git is used through the CLI
so a caller can supply either an ordinary repository or a blobless partial clone.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_SOURCE_FILE_BYTES = 256 * 1024
PARTIAL_CLONE_TIMEOUT_SECONDS = 1800
CLONE_ATTEMPTS = 3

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
    timeout: float = 120,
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


def _decode_text(data: bytes) -> str | None:
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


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
        result = _run_git(["cat-file", "blob", blob.object_id], repository=self.repository)
        if result.returncode != 0:
            raise RealFixContextError(f"cannot read {blob.path!r}: {_git_error(result)}")
        if len(result.stdout) > MAX_SOURCE_FILE_BYTES:
            return None
        return _decode_text(result.stdout)

    def context(
        self,
        base_commit: str,
        problem_statement: str,
        max_files: int = 8,
        max_chars: int = 60000,
        *,
        numbered: bool = False,
    ) -> str:
        """Build a bounded prompt containing the issue and base-version source files.

        Explicitly mentioned repository paths come first, then project metadata,
        then code files, then other source files (config/data formats), then
        prose documentation, each group lexically sorted. Code ranks above
        prose so documentation directories cannot crowd the files a code-edit
        task needs out of the file and character budgets. Test directories,
        symlinks, binary or non-UTF-8 data, and oversized blobs are excluded.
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
        )
        code: list[_Blob] = []
        other: list[_Blob] = []
        prose: list[_Blob] = []
        for blob in tree:
            if not _is_source_path(blob.path):
                continue
            if _is_code_path(blob.path):
                code.append(blob)
            elif _is_prose_path(blob.path):
                prose.append(blob)
            else:
                other.append(blob)
        candidates: list[_Blob] = []
        seen: set[str] = set()
        for blob in [*mentioned, *documentation, *code, *other, *prose]:
            if blob.path not in seen:
                candidates.append(blob)
                seen.add(blob.path)

        output = prefix
        included = 0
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
            body_budget = remaining - len(header) - len(footer)
            truncated = len(content) > body_budget
            body = content[:body_budget]
            if truncated:
                marker = "\n[file truncated]\n"
                body = content[: max(0, body_budget - len(marker))] + marker[:body_budget]
            if numbered:
                body = "".join(
                    f"{line_number:6d} | {line}\n"
                    for line_number, line in enumerate(body.splitlines(), 1)
                )
            output += header + body + footer
            included += 1
            if truncated:
                break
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
