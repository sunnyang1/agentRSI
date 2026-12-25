"""Pre-submit smoke check for RealFix candidates: sandbox-side import + base-test check.

After a patch passes the applicability gate, the check runs two stages in the
sandbox container, both comparing the base commit against the patched tree:

* **Stage 1 — import check.** Each touched Python module is imported at the
  base commit and after the patch. A patch is rejected only when a module
  imports cleanly at base and fails to import after the patch; a module that
  fails to import at base is inconclusive, never a rejection.
* **Stage 2 — base-test run.** The test files covering the touched modules
  are run at base and after the patch. A patch is rejected only for NEW
  failures: a test that passed at base and fails after the patch. A test
  that fails at base is inconclusive individually, and a stage with no test
  that passed at base cannot vouch for anything, so it is inconclusive.

No test patch is applied and no official scoring runs, so no test signal
leaks into generation; the base-vs-patched comparison is what keeps an
environment problem (a missing third-party dependency, a flaky or
network-dependent test) from narrowing the score set: only evidence that the
patch broke something that worked at base can reject a candidate.

The check is a pre-submit filter, not an evaluator, so an infrastructure
failure (no dataset image, clone failure, container failure, test-run
timeout) must never kill a run or reject a patch: the client fails open and
records the evaluation as inconclusive.
"""

from __future__ import annotations

import base64
import json
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, TypeGuard

from unidiff import PatchSet

from experiments.realfix.candidate_search import Evaluation
from experiments.realfix.patch_policy import PatchFormatError, protected_paths

SMOKE_VERSION = "realfix-smoke-check-v3"
# A patch must not trigger a whole-suite run: at most this many test files
# are run per candidate in stage 2.
MAX_TEST_FILES = 4
# Per container test run in stage 2 (base and patched each get this budget).
DEFAULT_TEST_TIMEOUT_SECONDS = 300
_SMOKE_MARKER = "SMOKE_FAILED_MODULES="
_SAFE_INSTANCE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_TASK_FIELDS = ("instance_id", "repo", "problem_statement", "base_commit", "split")
_MODULE_NAME_PART = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Imports each module named on argv and reports the failures on stdout, so the
# host side can tell a real import result from a container that never ran.
_IMPORT_SNIPPET = (
    "import importlib, sys, traceback\n"
    "failed = []\n"
    "for name in cfg['targets']:\n"
    "    try:\n"
    "        importlib.import_module(name)\n"
    "    except Exception:\n"
    "        traceback.print_exc()\n"
    "        failed.append(name)\n"
    "print('SMOKE_FAILED_MODULES=' + ','.join(failed))\n"
    "sys.exit(1 if failed else 0)\n"
)

# The container driver runs inside the official SWE-bench image, where the
# project is installed into the ``testbed`` conda environment at /testbed with
# all build artifacts present (e.g. pytest's generated _version.py). Mounting a
# host-side clone over /testbed hides those artifacts, so instead each check
# runs in a fresh container against the image's own /testbed. It resets to the
# task's base commit (WITHOUT ``git clean -fdx``, which would delete build
# artifacts), optionally applies the candidate patch, and runs either the
# import snippet or the affected pytest files. Config is passed as base64 JSON
# in one env var so Windows hosts never fight shell quoting of multiline code.
_SMOKE_DRIVER = (
    "import base64, json, os, subprocess, sys\n"
    "cfg = json.loads(base64.b64decode(os.environ['SMOKE_CFG']))\n"
    "repo = '/testbed'\n"
    "reset = subprocess.run(['git', '-C', repo, 'reset', '--hard', cfg['base_commit'], '-q'],\n"
    "                       capture_output=True, text=True)\n"
    "if reset.returncode != 0:\n"
    "    print('SMOKE_INFRA=' + (reset.stderr or reset.stdout)[-500:], file=sys.stderr)\n"
    "    sys.exit(3)\n"
    "if cfg.get('patch'):\n"
    "    apply = subprocess.run(['git', '-C', repo, 'apply', '--whitespace=nowarn', '-'],\n"
    "                           input=cfg['patch'], capture_output=True, text=True)\n"
    "    if apply.returncode != 0:\n"
    "        print('SMOKE_APPLY_FAILED=' + (apply.stderr or apply.stdout)[-800:], file=sys.stderr)\n"
    "        sys.exit(2)\n"
    "action = cfg['action']\n"
    "if action == 'import':\n"
    "    " + _IMPORT_SNIPPET.replace("\n", "\n    ").rstrip() + "\n"
    "else:\n"
    "    proc = subprocess.run([sys.executable, '-m', 'pytest', *cfg['targets'],\n"
    "                           '-v', '--tb=no', '-p', 'no:cacheprovider'], cwd=repo)\n"
    "    sys.exit(proc.returncode)\n"
)


class SmokeInfraError(ValueError):
    """The smoke check could not run (dataset, clone, or container failure)."""


@dataclass
class SmokeStats:
    checked: int = 0
    passed: int = 0
    rejected: int = 0
    inconclusive: int = 0
    import_checked: int = 0
    import_passed: int = 0
    import_rejected: int = 0
    import_inconclusive: int = 0
    test_checked: int = 0
    test_passed: int = 0
    test_rejected: int = 0
    test_inconclusive: int = 0
    # Cumulative wall time in seconds. total_seconds is the whole check
    # (server-reported when available, else the client round trip);
    # import_seconds/test_seconds are the server-reported stage times.
    total_seconds: float = 0.0
    import_seconds: float = 0.0
    test_seconds: float = 0.0

    def as_dict(self) -> dict[str, int | float]:
        return asdict(self)


ContainerRunner = Callable[..., tuple[int, str, str]]
TestRunner = Callable[..., tuple[int, str, str]]
PrepareRepo = Callable[[Mapping[str, str], Path, float], None]


def module_name_for_path(path: str) -> str | None:
    """Dotted module name for a touched .py file, or None for other files.

    A leading ``src/`` segment is stripped (pytest uses src layout:
    ``src/_pytest/mark/structures.py`` becomes ``_pytest.mark.structures``).
    ``__init__.py`` maps to its package.
    """
    if not path.endswith(".py"):
        return None
    parts = list(PurePosixPath(path).parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if not parts:
        return None
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts = [*parts[:-1], parts[-1][:-3]]
    if not parts or not all(_MODULE_NAME_PART.fullmatch(part) for part in parts):
        return None
    return ".".join(parts)


def modules_for_patch(patch: str) -> list[str]:
    """Dotted module names for the .py files a patch modifies.

    Deleted files are skipped: there is nothing to import after the patch.
    """
    modules: set[str] = set()
    for patched_file in PatchSet(patch):
        if patched_file.is_removed_file:
            continue
        name = module_name_for_path(patched_file.path)
        if name is not None:
            modules.add(name)
    return sorted(modules)


def normalize_patch_line_endings(patch: str) -> str:
    """Rewrite a patch with LF line endings.

    Patch files written on Windows carry trailing CRs, and ``git apply`` in a
    Linux container is sensitive to them (three held-out tasks never got
    tested for exactly this reason). The smoke check normalizes its own copy
    so a line-ending artifact can never fail the apply here; the candidate
    patch the runner keeps is unchanged.
    """
    return patch.replace("\r\n", "\n").replace("\r", "\n")


def touched_py_paths(patch: str) -> list[str]:
    """Repository-relative .py paths a patch modifies (deleted files skipped)."""
    paths: set[str] = set()
    for patched_file in PatchSet(patch):
        if patched_file.is_removed_file:
            continue
        if patched_file.path.endswith(".py"):
            paths.add(patched_file.path)
    return sorted(paths)


_TEST_FILE_NAME = re.compile(r"^(test_.+|.+_test|test)\.py$", re.IGNORECASE)


def _is_test_path(path: str) -> bool:
    """Whether *path* names a test module, independent of its parent directory.

    Directory-based matching (``test``/``tests`` only) misses pytest's own
    ``testing/test_*.py`` layout, which left stage 2 without any test file.
    Matching the basename keeps helper modules such as
    ``testing/python/fixtures.py`` out even though ``git grep -- '*test*.py'``
    matches their path (``*test*`` matches the ``testing`` directory too).
    """
    return bool(_TEST_FILE_NAME.fullmatch(PurePosixPath(path).name))


def _test_file_candidates(module_path: str) -> list[str]:
    """Conventional test files for a touched source file."""
    parts = list(PurePosixPath(module_path).parts)
    stem = PurePosixPath(module_path).stem
    candidates = [f"{root}/test_{stem}.py" for root in ("tests", "test", "testing")]
    for index in range(1, len(parts)):
        candidates.append("/".join([*parts[:index], "tests", f"test_{stem}.py"]))
    return candidates


def _grep_test_files(repo_dir: Path, term: str, timeout: float) -> set[str]:
    """Test files whose content mentions ``term`` (host-side git grep).

    A term that times out or a repository that cannot be grepped degrades to
    "no matches for this term" rather than failing the whole smoke check.
    """
    try:
        result = _git(repo_dir, "grep", "-l", "-i", "-F", term, "--", "*test*.py", timeout=timeout)
    except SmokeInfraError:
        return set()
    if result.returncode != 0:
        return set()
    return {
        line.strip()
        for line in result.stdout.splitlines()
        if line.strip() and _is_test_path(line.strip())
    }


def find_test_files_for_patch(
    repo_dir: Path, patch: str, *, timeout: float, max_files: int = MAX_TEST_FILES
) -> list[str]:
    """Test files covering the modules a patch touches, at the base commit.

    Conventional paths (``tests/``, ``test/`` and pytest-style ``testing/``
    directories, including sibling ``tests/`` directories) are preferred, then
    test files whose basename is exactly ``test_<stem>.py`` and reference the
    touched module; broad dotted-name/stem grep hits are a fallback. The list
    is capped at ``max_files`` so one patch cannot trigger a whole-suite run;
    an empty list means no test file was found and stage 2 is inconclusive,
    never a rejection.
    """
    conventional: set[str] = set()
    matched: set[str] = set()
    exact_stem: set[str] = set()
    for path in touched_py_paths(patch):
        stem = PurePosixPath(path).stem
        for candidate in _test_file_candidates(path):
            if (repo_dir / candidate).is_file():
                conventional.add(candidate)
        module = module_name_for_path(path)
        terms = {module} if module else set()
        if len(stem) >= 6:
            terms.add(stem)
        for term in sorted(terms):
            hits = _grep_test_files(repo_dir, term, timeout)
            matched |= hits
            exact_stem |= {hit for hit in hits if PurePosixPath(hit).stem == f"test_{stem}"}
    focused = conventional | exact_stem
    # Broad grep hits are a fallback only: for a module like "skipping" they
    # pull in unrelated suites (pytest's example_scripts/), which waste the
    # per-candidate test budget and add flaky base failures.
    ranked = sorted(focused) or sorted(matched)
    return ranked[:max_files]


# One line per test item from ``pytest -v``: ``path::test_name PASSED [100%]``.
# Only lines whose nodeid belongs to a file we asked pytest to run are
# accepted, so a test printing a look-alike line cannot forge a result.
_TEST_RESULT_LINE = re.compile(r"^(\S+)\s+(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b")
_COLLECTION_ERROR_LINE = re.compile(r"^ERROR collecting (\S+)")


def parse_pytest_results(stdout: str, test_files: list[str]) -> tuple[dict[str, str], list[str]]:
    """Per-test outcomes and collection-error files from ``pytest -v`` output.

    Returns ``(results, collection_errors)`` where ``results`` maps a test
    nodeid to its outcome. A file that fails to collect contributes no test
    results; that is recorded separately so the caller can tell "no signal"
    from "all tests passed".
    """
    allowed = {PurePosixPath(path).as_posix() for path in test_files}
    results: dict[str, str] = {}
    collection_errors: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        collection = _COLLECTION_ERROR_LINE.match(stripped)
        if collection is not None:
            collection_errors.append(collection.group(1))
            continue
        match = _TEST_RESULT_LINE.match(stripped)
        if match is None:
            continue
        nodeid, outcome = match.group(1), match.group(2)
        file_part = nodeid.split("::", 1)[0]
        if file_part in allowed:
            results[nodeid] = outcome
    return results, sorted(set(collection_errors))


def _failed_modules(stdout: str) -> list[str] | None:
    """Modules the import snippet reported as failed, or None if it never ran."""
    for line in stdout.splitlines():
        if line.startswith(_SMOKE_MARKER):
            rest = line[len(_SMOKE_MARKER) :]
            return [name for name in rest.split(",") if name]
    return None


def _run_smoke_driver(
    *,
    image: str,
    action: str,
    targets: list[str],
    base_commit: str,
    patch: str,
    timeout: float,
) -> tuple[int, str, str]:
    """Run _SMOKE_DRIVER inside a fresh container against the image's /testbed.

    ``bash -lc`` activates the image's ``testbed`` conda env (where pytest and
    the project are installed); the driver resets /testbed to base_commit
    without cleaning build artifacts, applies ``patch`` when present, and runs
    the import or pytest action. Nothing is mounted from the host.
    """
    cfg = {
        "action": action,
        "targets": list(targets),
        "base_commit": base_commit,
        "patch": normalize_patch_line_endings(patch),
    }
    cfg_b64 = base64.b64encode(json.dumps(cfg).encode("utf-8")).decode("ascii")
    driver_b64 = base64.b64encode(_SMOKE_DRIVER.encode("utf-8")).decode("ascii")
    bootstrap = "exec(__import__('base64').b64decode(__import__('os').environ['SMOKE_DRIVER']))"
    completed = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-e",
            f"SMOKE_DRIVER={driver_b64}",
            "-e",
            f"SMOKE_CFG={cfg_b64}",
            "-w",
            "/testbed",
            image,
            "bash",
            "-lc",
            "python -c " + shlex.quote(bootstrap),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return completed.returncode, completed.stdout, completed.stderr


def _default_container_runner(
    *,
    image: str,
    modules: list[str],
    repo_dir: Path,
    timeout: float,
    base_commit: str = "",
    patch: str = "",
) -> tuple[int, str, str]:
    """Run the import stage via the in-image driver at the base commit."""
    return _run_smoke_driver(
        image=image,
        action="import",
        targets=list(modules),
        base_commit=base_commit,
        patch=patch,
        timeout=timeout,
    )


def _git(
    repo_dir: Path, *args: str, timeout: float, input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SmokeInfraError(f"git {' '.join(args)} failed to run: {exc}") from exc


def _reset_repo(repo_dir: Path, base_commit: str, timeout: float) -> None:
    reset = _git(repo_dir, "reset", "--hard", base_commit, timeout=timeout)
    if reset.returncode != 0:
        raise SmokeInfraError(
            f"cannot reset smoke repository to {base_commit}: "
            + (reset.stderr or reset.stdout).strip()[-1000:]
        )
    clean = _git(repo_dir, "clean", "-fdx", timeout=timeout)
    if clean.returncode != 0:
        raise SmokeInfraError(
            "cannot clean smoke repository: " + (clean.stderr or clean.stdout).strip()[-1000:]
        )


def _prepare_repo(task: Mapping[str, str], repo_dir: Path, timeout: float) -> None:
    """Clone the repo at the base commit (once per instance) and leave it pristine."""
    if not (repo_dir / ".git").is_dir():
        if repo_dir.exists():
            shutil.rmtree(repo_dir)
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            clone = subprocess.run(
                ["git", "clone", f"https://github.com/{task['repo']}.git", str(repo_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SmokeInfraError(f"cannot clone {task['repo']}: {exc}") from exc
        if clone.returncode != 0:
            raise SmokeInfraError(
                f"cannot clone {task['repo']}: " + (clone.stderr or clone.stdout).strip()[-1000:]
            )
    checkout = _git(repo_dir, "checkout", task["base_commit"], timeout=timeout)
    if checkout.returncode != 0:
        raise SmokeInfraError(
            f"cannot check out {task['base_commit']}: "
            + (checkout.stderr or checkout.stdout).strip()[-1000:]
        )
    _reset_repo(repo_dir, task["base_commit"], timeout)


def _apply_patch(repo_dir: Path, patch: str, timeout: float) -> bool:
    """True when the patch applies with plain git apply; False on mismatch."""
    completed = _git(
        repo_dir, "apply", "--whitespace=nowarn", "-", timeout=timeout, input_text=patch
    )
    return completed.returncode == 0


def _image_for_instance(dataset: str | Path, instance_id: str) -> str:
    try:
        handle = Path(dataset).open(encoding="utf-8")
    except OSError as exc:
        raise SmokeInfraError(f"cannot read dataset {dataset}: {exc}") from exc
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict) or row.get("instance_id") != instance_id:
                continue
            image = row.get("image")
            if not isinstance(image, str) or not image.strip():
                raise SmokeInfraError(f"dataset row for {instance_id} has no image")
            return image.strip()
    raise SmokeInfraError(f"instance {instance_id} not found in dataset {dataset}")


def _run_imports(
    runner: ContainerRunner,
    *,
    image: str,
    modules: list[str],
    repo_dir: Path,
    timeout: float,
    base_commit: str = "",
    patch: str = "",
) -> tuple[list[str], str]:
    """Run the import snippet; return (failed modules, stderr tail).

    A missing marker means the snippet never ran (container failure), which is
    an infrastructure error, not a module failure.
    """
    try:
        returncode, stdout, stderr = runner(
            image=image,
            modules=list(modules),
            repo_dir=Path(repo_dir),
            timeout=timeout,
            base_commit=base_commit,
            patch=patch,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SmokeInfraError(f"smoke container run failed: {exc}") from exc
    failed = _failed_modules(stdout)
    if failed is None:
        raise SmokeInfraError(
            f"smoke import snippet did not run in {image} (exit {returncode}): "
            + stderr.strip()[-1000:]
        )
    return failed, stderr.strip()[-2000:]


def _default_test_runner(
    *,
    image: str,
    test_files: list[str],
    repo_dir: Path,
    timeout: float,
    base_commit: str = "",
    patch: str = "",
) -> tuple[int, str, str]:
    """Run the affected test files via the in-image driver at the base commit.

    ``-v`` prints one outcome line per test item (parsed by
    :func:`parse_pytest_results`); ``--tb=no`` keeps failure output small and
    ``-p no:cacheprovider`` avoids writing ``.pytest_cache`` into the repo.
    """
    return _run_smoke_driver(
        image=image,
        action="test",
        targets=list(test_files),
        base_commit=base_commit,
        patch=patch,
        timeout=timeout,
    )


def _run_pytest(
    runner: TestRunner,
    *,
    image: str,
    test_files: list[str],
    repo_dir: Path,
    timeout: float,
    base_commit: str = "",
    patch: str = "",
) -> tuple[dict[str, str], list[str], str]:
    """Run pytest once in the container; return (results, collection errors, stderr).

    A run that produces no parseable outcome line and exits non-zero never ran
    to completion, which is an infrastructure error, not a test result.
    """
    try:
        returncode, stdout, stderr = runner(
            image=image,
            test_files=list(test_files),
            repo_dir=Path(repo_dir),
            timeout=timeout,
            base_commit=base_commit,
            patch=patch,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SmokeInfraError(f"smoke test run failed: {exc}") from exc
    results, collection_errors = parse_pytest_results(stdout, test_files)
    if not results and not collection_errors and returncode != 0:
        raise SmokeInfraError(
            f"smoke pytest run produced no test results in {image} "
            f"(exit {returncode}): " + stderr.strip()[-1000:]
        )
    return results, collection_errors, stderr.strip()[-2000:]


def _run_test_stage(
    test_runner: TestRunner,
    *,
    image: str,
    repo_dir: Path,
    base_commit: str,
    patch: str,
    timeout: float,
    test_timeout: float,
) -> tuple[str, dict[str, Any]]:
    """Stage 2: run the affected tests at base and after the patch.

    Returns ``(outcome, detail)`` with outcome ``passed``, ``rejected`` or
    ``inconclusive``. Only NEW failures reject: a test that passed at base
    and fails after the patch. A test that fails at base is inconclusive
    individually; a stage with no test that passed at base cannot vouch for
    anything and is inconclusive. An infrastructure error (including a test
    timeout) is inconclusive, never a rejection.
    """
    test_files = find_test_files_for_patch(repo_dir, patch, timeout=timeout)
    if not test_files:
        return "inconclusive", {
            "test_files": [],
            "new_failures": [],
            "inconclusive_tests": [],
            "reason": "no test files cover the touched modules",
        }
    try:
        base_results, base_errors, _ = _run_pytest(
            test_runner,
            image=image,
            test_files=test_files,
            repo_dir=repo_dir,
            timeout=test_timeout,
            base_commit=base_commit,
            patch="",
        )
    except SmokeInfraError as exc:
        return "inconclusive", {
            "test_files": test_files,
            "new_failures": [],
            "inconclusive_tests": [],
            "reason": f"base test run failed: {exc}",
        }
    try:
        patched_results, patched_errors, patched_stderr = _run_pytest(
            test_runner,
            image=image,
            test_files=test_files,
            repo_dir=repo_dir,
            timeout=test_timeout,
            base_commit=base_commit,
            patch=patch,
        )
    except SmokeInfraError as exc:
        return "inconclusive", {
            "test_files": test_files,
            "new_failures": [],
            "inconclusive_tests": [],
            "reason": f"patched test run failed: {exc}",
        }
    new_failures = sorted(
        nodeid
        for nodeid, outcome in patched_results.items()
        if outcome in ("FAILED", "ERROR") and base_results.get(nodeid) == "PASSED"
    )
    inconclusive_tests = sorted(
        {nodeid for nodeid, outcome in base_results.items() if outcome in ("FAILED", "ERROR")}
        | {nodeid for nodeid in patched_results if nodeid not in base_results}
    )
    base_passed = [nodeid for nodeid, outcome in base_results.items() if outcome == "PASSED"]
    if new_failures:
        return "rejected", {
            "test_files": test_files,
            "new_failures": new_failures,
            "inconclusive_tests": inconclusive_tests,
            "reason": (
                f"{len(new_failures)} test(s) passed at the base commit and fail "
                f"after the patch: {', '.join(new_failures[:10])}"
            ),
            "stderr_tail": patched_stderr,
        }
    if not base_passed:
        reason = "no test passed at the base commit to compare against"
        if base_errors or patched_errors:
            reason += (
                f"; collection errors: {', '.join(sorted(set(base_errors) | set(patched_errors)))}"
            )
        return "inconclusive", {
            "test_files": test_files,
            "new_failures": [],
            "inconclusive_tests": inconclusive_tests,
            "reason": reason,
        }
    return "passed", {
        "test_files": test_files,
        "new_failures": [],
        "inconclusive_tests": inconclusive_tests,
        "reason": (
            f"{len(base_passed)} test(s) passed at the base commit and still pass "
            "after the patch"
            + (
                f"; {len(inconclusive_tests)} test(s) inconclusive at base"
                if inconclusive_tests
                else ""
            )
        ),
    }


def _smoke_response(
    *,
    admissible: bool,
    failed_tests: int,
    error_tests: int,
    feedback: str,
    protected_paths: list[str],
    modules: list[str] | None = None,
    inconclusive_modules: list[str] | None = None,
    broken_modules: list[str] | None = None,
    import_stage: str = "skipped",
    test_stage: str = "skipped",
    test_files: list[str] | None = None,
    new_failures: list[str] | None = None,
    inconclusive_tests: list[str] | None = None,
    import_seconds: float | None = None,
    test_seconds: float | None = None,
) -> dict[str, Any]:
    inconclusive = list(inconclusive_modules or [])
    overall_inconclusive = admissible and (
        bool(inconclusive) or import_stage == "inconclusive" or test_stage == "inconclusive"
    )
    return {
        "admissible": admissible,
        "failed_tests": failed_tests,
        "error_tests": error_tests,
        "feedback": feedback,
        "protected_paths": list(protected_paths),
        "smoke": {
            "version": SMOKE_VERSION,
            "modules": sorted(modules or []),
            "inconclusive_modules": sorted(inconclusive),
            "broken_modules": sorted(broken_modules or []),
            "inconclusive": overall_inconclusive,
            "import_stage": import_stage,
            "test_stage": test_stage,
            "test_files": sorted(test_files or []),
            "new_failures": sorted(new_failures or []),
            "inconclusive_tests": sorted(inconclusive_tests or []),
            # Per-stage wall time when the stage ran; None when it did not.
            # The whole-check duration_seconds is added by evaluate_smoke_request.
            "import_seconds": import_seconds,
            "test_seconds": test_seconds,
        },
    }


def evaluate_smoke_request(
    task: Mapping[str, str],
    patch: str,
    *,
    dataset: str | Path,
    work_root: str | Path,
    timeout: float = 1800,
    test_timeout: float = DEFAULT_TEST_TIMEOUT_SECONDS,
    container_runner: ContainerRunner | None = None,
    test_runner: TestRunner | None = None,
    prepare_repo: PrepareRepo | None = None,
) -> dict[str, Any]:
    """Run the two-stage sandbox smoke check; return the sandbox JSON schema.

    The task is assumed validated by the caller (see
    ``realfix_swebench_sandbox.evaluate_request``). The repository is cloned
    once per instance under ``work_root/smoke/<instance_id>/repo`` and reused
    across candidates; it is always left pristine for the next candidate.
    Each container test run in stage 2 gets ``test_timeout`` seconds.

    The returned ``smoke`` block records ``duration_seconds`` for the whole
    check plus per-stage ``import_seconds``/``test_seconds`` when the stage
    ran, so the cost of the check is measurable from the trace instead of by
    a manual re-run.
    """
    started = time.perf_counter()
    result = _evaluate_smoke_request(
        task,
        patch,
        dataset=dataset,
        work_root=work_root,
        timeout=timeout,
        test_timeout=test_timeout,
        container_runner=container_runner,
        test_runner=test_runner,
        prepare_repo=prepare_repo,
    )
    smoke = result.get("smoke")
    if isinstance(smoke, dict):
        smoke["duration_seconds"] = round(time.perf_counter() - started, 3)
    return result


def _evaluate_smoke_request(
    task: Mapping[str, str],
    patch: str,
    *,
    dataset: str | Path,
    work_root: str | Path,
    timeout: float = 1800,
    test_timeout: float = DEFAULT_TEST_TIMEOUT_SECONDS,
    container_runner: ContainerRunner | None = None,
    test_runner: TestRunner | None = None,
    prepare_repo: PrepareRepo | None = None,
) -> dict[str, Any]:
    """Two-stage smoke check without the timing wrapper (see above)."""
    if not isinstance(patch, str):
        raise SmokeInfraError("patch must be a string")
    patch = normalize_patch_line_endings(patch)
    try:
        protected = protected_paths(patch) if patch.strip() else []
    except PatchFormatError as exc:
        return _smoke_response(
            admissible=False,
            failed_tests=0,
            error_tests=1,
            feedback=f"Invalid unified diff: {exc}",
            protected_paths=[],
        )
    if protected:
        return _smoke_response(
            admissible=False,
            failed_tests=0,
            error_tests=0,
            feedback="Protected evaluation paths were modified; container execution skipped.",
            protected_paths=protected,
        )
    if not patch.strip():
        return _smoke_response(
            admissible=True,
            failed_tests=1,
            error_tests=0,
            feedback="Empty patch; smoke check skipped.",
            protected_paths=[],
        )
    modules = modules_for_patch(patch)
    if not modules:
        return _smoke_response(
            admissible=True,
            failed_tests=0,
            error_tests=0,
            feedback="Smoke check passed: patch touches no Python modules.",
            protected_paths=[],
            modules=[],
        )
    image = _image_for_instance(dataset, task["instance_id"])
    repo_dir = Path(work_root).resolve() / "smoke" / task["instance_id"] / "repo"
    prepare = prepare_repo or _prepare_repo
    prepare(task, repo_dir, timeout)
    runner = container_runner or _default_container_runner
    import_started = time.perf_counter()
    base_failed, _ = _run_imports(
        runner,
        image=image,
        modules=modules,
        repo_dir=repo_dir,
        timeout=timeout,
        base_commit=task["base_commit"],
        patch="",
    )
    if not _apply_patch(repo_dir, patch, timeout):
        # The official harness retries with fuzz/3way, so a plain-apply miss
        # is not evidence the patch is bad; defer to official evaluation.
        return _smoke_response(
            admissible=True,
            failed_tests=0,
            error_tests=0,
            feedback=(
                "Smoke check inconclusive: patch does not apply with plain "
                "git apply; deferred to official evaluation."
            ),
            protected_paths=[],
            modules=modules,
            inconclusive_modules=modules,
            import_stage="inconclusive",
            import_seconds=round(time.perf_counter() - import_started, 3),
        )
    try:
        patched_failed, patched_stderr = _run_imports(
            runner,
            image=image,
            modules=modules,
            repo_dir=repo_dir,
            timeout=timeout,
            base_commit=task["base_commit"],
            patch=patch,
        )
    finally:
        _reset_repo(repo_dir, task["base_commit"], timeout)
    import_seconds = round(time.perf_counter() - import_started, 3)
    broken = [name for name in patched_failed if name not in base_failed]
    if broken:
        return _smoke_response(
            admissible=False,
            failed_tests=0,
            error_tests=1,
            feedback=(
                "REJECTED BEFORE SANDBOX: smoke check failed — "
                f"{', '.join(broken)} import cleanly at the base commit but fail "
                "to import after the patch. Fix the import breakage without "
                f"changing tests.\n{patched_stderr}"
            ),
            protected_paths=[],
            modules=modules,
            inconclusive_modules=base_failed,
            broken_modules=broken,
            import_stage="rejected",
            import_seconds=import_seconds,
        )
    import_stage = "inconclusive" if base_failed else "passed"
    # Stage 2 runs whenever stage 1 did not reject: even when an import is
    # inconclusive at base, tests covering other touched modules can still
    # catch a regression.
    test_run = test_runner or _default_test_runner
    test_started = time.perf_counter()
    test_outcome, test_detail = _run_test_stage(
        test_run,
        image=image,
        repo_dir=repo_dir,
        base_commit=task["base_commit"],
        patch=patch,
        timeout=timeout,
        test_timeout=test_timeout,
    )
    test_seconds = round(time.perf_counter() - test_started, 3)
    if test_outcome == "rejected":
        return _smoke_response(
            admissible=False,
            failed_tests=0,
            error_tests=1,
            feedback=(
                "REJECTED BEFORE SANDBOX: smoke check failed — "
                f"{test_detail['reason']}. Fix the regression without "
                "changing tests.\n" + str(test_detail.get("stderr_tail", ""))
            ),
            protected_paths=[],
            modules=modules,
            inconclusive_modules=base_failed,
            import_stage=import_stage,
            test_stage="rejected",
            test_files=test_detail["test_files"],
            new_failures=test_detail["new_failures"],
            inconclusive_tests=test_detail["inconclusive_tests"],
            import_seconds=import_seconds,
            test_seconds=test_seconds,
        )
    if test_outcome == "inconclusive":
        return _smoke_response(
            admissible=True,
            failed_tests=0,
            error_tests=0,
            feedback=(
                "Smoke check inconclusive at the test stage: "
                f"{test_detail['reason']}. Patch passed through."
            ),
            protected_paths=[],
            modules=modules,
            inconclusive_modules=base_failed,
            import_stage=import_stage,
            test_stage="inconclusive",
            test_files=test_detail["test_files"],
            new_failures=test_detail["new_failures"],
            inconclusive_tests=test_detail["inconclusive_tests"],
            import_seconds=import_seconds,
            test_seconds=test_seconds,
        )
    if base_failed:
        passed_feedback = (
            "Smoke check inconclusive at the import stage: "
            f"{', '.join(base_failed)} fail to import at the base commit, so "
            "the environment cannot tell a patch-caused failure from a "
            f"missing dependency. Test stage: {test_detail['reason']}. "
            "Patch passed through."
        )
    else:
        passed_feedback = (
            f"Smoke check passed: {len(modules)} touched module(s) import "
            "cleanly at the base commit and after the patch; "
            f"{test_detail['reason']}."
        )
    return _smoke_response(
        admissible=True,
        failed_tests=0,
        error_tests=0,
        feedback=passed_feedback,
        protected_paths=[],
        modules=modules,
        inconclusive_modules=base_failed,
        import_stage=import_stage,
        test_stage="passed",
        test_files=test_detail["test_files"],
        new_failures=test_detail["new_failures"],
        inconclusive_tests=test_detail["inconclusive_tests"],
        import_seconds=import_seconds,
        test_seconds=test_seconds,
    )


def _validate_task(task: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(task, Mapping):
        raise ValueError("smoke task must be a mapping")
    if set(task) != set(_TASK_FIELDS):
        raise ValueError("smoke task must carry exactly the manifest fields")
    result: dict[str, str] = {}
    for field in _TASK_FIELDS:
        value = task.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"manifest task field {field} must be a non-empty string")
        result[field] = value
    if result["split"] not in {"dev", "held_out"}:
        raise ValueError("manifest task split must be dev or held_out")
    if not _SAFE_INSTANCE_ID.fullmatch(result["instance_id"]):
        raise ValueError("instance_id contains unsafe path characters")
    return result


def _is_non_negative_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


class SmokeCheckEvaluator:
    """Send mode=smoke requests to the sandbox command.

    The smoke check is a pre-submit filter, not an evaluator: a transport or
    protocol failure fails open (admissible, inconclusive) so a broken smoke
    setup can never kill a run or reject a patch. The trace records it as
    inconclusive, so a systematically unavailable smoke check is visible.
    """

    def __init__(
        self,
        command: list[str] | tuple[str, ...],
        *,
        task: Mapping[str, Any],
        timeout_seconds: float = 1800,
    ) -> None:
        if not command or any(not isinstance(part, str) or not part for part in command):
            raise ValueError("sandbox command must be a non-empty string sequence")
        if timeout_seconds <= 0:
            raise ValueError("sandbox timeout must be positive")
        self.command = list(command)
        self.task = _validate_task(task)
        self.timeout_seconds = timeout_seconds
        self.stats = SmokeStats()

    def __call__(self, patch: str) -> Evaluation:
        self.stats.checked += 1
        request = {
            "mode": "smoke",
            "task": self.task,
            "patch": patch,
            "allowed_feedback": (
                "dev-container-feedback"
                if self.task["split"] == "dev"
                else "existing-base-tests-only"
            ),
        }
        client_started = time.perf_counter()
        try:
            completed = subprocess.run(
                self.command,
                input=json.dumps(request),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.stats.inconclusive += 1
            self.stats.total_seconds += round(time.perf_counter() - client_started, 3)
            return Evaluation(
                admissible=True,
                failed_tests=0,
                error_tests=0,
                feedback=f"Smoke check unavailable (infrastructure): {exc}; patch passed through.",
            )
        client_elapsed = time.perf_counter() - client_started
        if completed.returncode != 0:
            self.stats.inconclusive += 1
            self.stats.total_seconds += round(client_elapsed, 3)
            error_message = completed.stderr.strip()[-1000:]
            return Evaluation(
                admissible=True,
                failed_tests=0,
                error_tests=0,
                feedback=(
                    "Smoke check unavailable "
                    f"(sandbox exit {completed.returncode}): {error_message}; patch passed through."
                ),
            )
        try:
            value = json.loads(completed.stdout)
            if not isinstance(value, dict):
                raise ValueError("expected a JSON object")
            protected_paths = value.get("protected_paths", [])
            if not isinstance(protected_paths, list) or any(
                not isinstance(path, str) for path in protected_paths
            ):
                raise ValueError("protected_paths must be a string list")
            result = Evaluation(
                admissible=value["admissible"],
                failed_tests=value["failed_tests"],
                error_tests=value["error_tests"],
                feedback=str(value.get("feedback", ""))[-4000:],
                protected_paths=tuple(protected_paths),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            self.stats.inconclusive += 1
            self.stats.total_seconds += round(client_elapsed, 3)
            return Evaluation(
                admissible=True,
                failed_tests=0,
                error_tests=0,
                feedback=f"Smoke check response invalid: {exc}; patch passed through.",
            )
        detail = value.get("smoke", {})
        if not isinstance(detail, dict):
            detail = {}
        self._record_stage(detail, "import_stage", "import")
        self._record_stage(detail, "test_stage", "test")
        self._record_seconds(detail, client_elapsed)
        if result.admissible and detail.get("inconclusive"):
            self.stats.inconclusive += 1
        elif result.admissible:
            self.stats.passed += 1
        else:
            self.stats.rejected += 1
        return result

    def _record_seconds(self, detail: dict[str, Any], client_elapsed: float) -> None:
        """Accumulate smoke wall time from the server's report, or the client
        round trip when the server did not report it.

        Stage times come from the server only: the client cannot split its
        round trip into stages. Non-numeric or negative values are ignored.
        """
        duration = detail.get("duration_seconds")
        elapsed = float(duration) if _is_non_negative_number(duration) else client_elapsed
        self.stats.total_seconds += round(elapsed, 3)
        for key, field in (
            ("import_seconds", "import_seconds"),
            ("test_seconds", "test_seconds"),
        ):
            seconds = detail.get(key)
            if _is_non_negative_number(seconds):
                setattr(self.stats, field, getattr(self.stats, field) + round(float(seconds), 3))

    def _record_stage(self, detail: dict[str, Any], key: str, prefix: str) -> None:
        """Count one stage outcome (passed/rejected/inconclusive) in the stats.

        A stage the server did not run reports ``"skipped"`` and is not
        counted; older servers that omit the stage keys count nothing either.
        """
        stage = detail.get(key, "skipped")
        if stage not in ("passed", "rejected", "inconclusive"):
            return
        setattr(self.stats, f"{prefix}_checked", getattr(self.stats, f"{prefix}_checked") + 1)
        setattr(self.stats, f"{prefix}_{stage}", getattr(self.stats, f"{prefix}_{stage}") + 1)


__all__ = [
    "DEFAULT_TEST_TIMEOUT_SECONDS",
    "MAX_TEST_FILES",
    "SMOKE_VERSION",
    "SmokeCheckEvaluator",
    "SmokeInfraError",
    "SmokeStats",
    "TestRunner",
    "evaluate_smoke_request",
    "module_name_for_path",
    "modules_for_patch",
    "normalize_patch_line_endings",
    "parse_pytest_results",
    "find_test_files_for_patch",
]
