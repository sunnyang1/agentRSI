"""Local applicability gate for RealFix candidates.

Every candidate used to be sent to the container before anyone checked whether it
was a diff at all. On held-out data 471 of 496 candidates never applied, so the
sandbox spent its time rejecting malformed model output and the governed arms had
no admissible candidate to promote.

The gate is deliberately **not stricter than the evaluator**:

* malformed diffs, protected edits, and patches that target paths absent from the
  base tree are rejected locally (they cannot apply under any fallback);
* a context mismatch on an existing path is passed through by default, because
  the official harness retries with ``--3way``, ``--reject``, and
  ``patch --fuzz=5``; rejecting it locally would silently change the score set.

Held-out generation uses the project's own strict adapter (plain ``git apply``),
so it passes ``strict=True`` and gets the mismatch rejection locally.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from unidiff import PatchSet

from experiments.realfix import RealFixError
from experiments.realfix.candidate_search import Evaluation
from experiments.realfix.patch_policy import (
    PatchFormatError,
    changed_paths,
    protected_paths,
)

GATE_VERSION = "realfix-applicability-gate-v2"
_GIT_TIMEOUT_SECONDS = 120


class PatchGateError(RealFixError):
    """The gate could not run (missing commit, broken repository)."""


@dataclass
class GateStats:
    checked: int = 0
    invalid_diff: int = 0
    protected: int = 0
    path_missing: int = 0
    strict_mismatch: int = 0
    passed: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


class PatchApplicabilityGate:
    """Reject candidates that cannot possibly apply, without narrowing the score set."""

    def __init__(
        self,
        repository: str | Path,
        base_commit: str,
        work_root: str | Path,
        *,
        strict: bool = False,
        timeout_seconds: float = _GIT_TIMEOUT_SECONDS,
    ) -> None:
        if not isinstance(base_commit, str) or not base_commit.strip():
            raise PatchGateError("base_commit must be a non-empty string")
        if timeout_seconds <= 0:
            raise PatchGateError("gate timeout must be positive")
        self.repository = Path(repository)
        self.base_commit = base_commit.strip()
        self.strict = strict
        self.timeout_seconds = timeout_seconds
        self._index_root = (Path(work_root) / "applycheck").resolve()
        self.stats = GateStats()

    def evaluate(self, patch: str) -> Evaluation | None:
        """Return a rejection, or ``None`` when the patch may go to the sandbox."""
        self.stats.checked += 1
        if not patch.strip():
            # Empty output is a legitimate model failure that the sandbox already
            # records consistently; do not reclassify it here.
            self.stats.passed += 1
            return None
        try:
            changed_paths(patch)
        except PatchFormatError as exc:
            self.stats.invalid_diff += 1
            return Evaluation(
                admissible=False,
                failed_tests=0,
                error_tests=1,
                feedback=(
                    "REJECTED BEFORE SANDBOX: the response is not a valid unified diff. "
                    f"{exc}. Return one `diff --git` patch with correct hunk headers."
                ),
            )
        protected = protected_paths(patch)
        if protected:
            self.stats.protected += 1
            return Evaluation(
                admissible=False,
                failed_tests=0,
                error_tests=0,
                feedback=(
                    "REJECTED BEFORE SANDBOX: the patch edits protected evaluation paths: "
                    f"{', '.join(protected)}. Fix only source files."
                ),
                protected_paths=tuple(protected),
            )

        accepted, detail = self._apply_check(patch)
        if accepted:
            self.stats.passed += 1
            return None
        missing = self._missing_paths(patch)
        if missing:
            self.stats.path_missing += 1
            return Evaluation(
                admissible=False,
                failed_tests=0,
                error_tests=1,
                feedback=(
                    "REJECTED BEFORE SANDBOX: the patch targets paths that do not exist "
                    f"at {self.base_commit}: {', '.join(missing)}.\n"
                    f"Git said:\n{detail}\n"
                    "Use only paths listed in SOURCE CONTEXT and do not invent files."
                ),
            )
        if self.strict:
            self.stats.strict_mismatch += 1
            return Evaluation(
                admissible=False,
                failed_tests=0,
                error_tests=1,
                feedback=(
                    "REJECTED BEFORE SANDBOX: the patch does not apply at "
                    f"{self.base_commit}. Git said:\n{detail}\n"
                    "Re-read the supplied source context and match its context lines exactly."
                ),
            )
        # A context mismatch on existing paths may still apply under the official
        # fallbacks; let the evaluator decide and keep the score set unchanged.
        self.stats.passed += 1
        return None

    def _missing_paths(self, patch: str) -> list[str]:
        """Paths the patch expects at the base commit but which are not there.

        A file creation (``--- /dev/null``) is legitimate and skipped; renames and
        deletions are checked against their source side.
        """
        missing: list[str] = []
        for patched_file in PatchSet(patch):
            if patched_file.source_file == "/dev/null":
                continue
            path = patched_file.path
            if path == "/dev/null":
                path = patched_file.source_file.removeprefix("a/")
            if not self._path_exists(path):
                missing.append(path)
        return missing

    def _path_exists(self, path: str) -> bool:
        result = subprocess.run(
            ["git", "-C", str(self.repository), "cat-file", "-e", f"{self.base_commit}:{path}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self.timeout_seconds,
            check=False,
        )
        return result.returncode == 0

    def _apply_check(self, patch: str) -> tuple[bool, str]:
        self._index_root.mkdir(parents=True, exist_ok=True)
        index_path = self._index_root / (
            f"{os.getpid()}-{hashlib.sha256(patch.encode('utf-8')).hexdigest()[:16]}.index"
        )
        if index_path.exists():
            index_path.unlink()
        environment = os.environ.copy()
        environment.update(
            GIT_INDEX_FILE=str(index_path),
            GIT_TERMINAL_PROMPT="0",
            GIT_OPTIONAL_LOCKS="0",
        )
        git = [
            "git",
            "-C",
            str(self.repository),
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
        ]
        try:
            seeded = subprocess.run(
                [*git, "read-tree", self.base_commit],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_seconds,
                check=False,
                env=environment,
            )
            if seeded.returncode != 0:
                raise PatchGateError(
                    "cannot read the base tree for the applicability check: "
                    + (seeded.stderr or seeded.stdout).strip()[-1000:]
                )
            checked = subprocess.run(
                [*git, "apply", "--cached", "--check", "--whitespace=nowarn", "-"],
                input=patch.encode("utf-8"),
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
                env=environment,
            )
            detail = (checked.stderr or checked.stdout).decode("utf-8", errors="replace").strip()
            return checked.returncode == 0, detail[-2000:]
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PatchGateError(f"applicability check failed to run: {exc}") from exc
        finally:
            index_path.unlink(missing_ok=True)


__all__ = [
    "GATE_VERSION",
    "GateStats",
    "PatchApplicabilityGate",
    "PatchGateError",
]
