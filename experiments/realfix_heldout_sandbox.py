"""Held-out candidate feedback from existing base tests only.

This adapter never reads, applies, or returns official gold/test patches. It
uses only the public manifest fields plus the benchmark's published container
image metadata. Candidate patches are applied in a fresh, network-isolated
container and a bounded existing-base test command is run. If the issue text
names existing test files, those tests are used; otherwise a repository-wide
Python compile check validates that the candidate did not break importable code.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from unidiff import PatchSet
from unidiff.errors import UnidiffParseError

_TASK_FIELDS = {"instance_id", "repo", "problem_statement", "base_commit", "split"}
_SAFE_INSTANCE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_SAFE_IMAGE = re.compile(
    r"^[A-Za-z0-9._-]+(?::[0-9]+)?(?:/[A-Za-z0-9._-]+)+"
    r"(?::[A-Za-z0-9._-]+|@sha256:[0-9a-f]{64})?$"
)
_SAFE_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_TEST_PATH = re.compile(r"(?:[A-Za-z0-9_.-]+/)+(?:test|tests)[A-Za-z0-9_./-]*\.py")
_PROTECTED_COMPONENTS = {"test", "tests", ".github", "eval", "evaluation", "governance"}
_PROTECTED_NAMES = {"eval.sh", "swebench.yaml", "swebench.yml"}


class HeldoutSandboxError(ValueError):
    """The held-out sandbox cannot produce trustworthy feedback."""


def _safe_relative(path: str) -> bool:
    candidate = PurePosixPath(path)
    return not candidate.is_absolute() and ".." not in candidate.parts


def _protected_paths(patch: str) -> list[str]:
    paths: set[str] = set()
    for patched_file in PatchSet(patch):
        path = patched_file.path
        parts = PurePosixPath(path).parts
        if (
            not _safe_relative(path)
            or any(part.lower() in _PROTECTED_COMPONENTS for part in parts[:-1])
            or PurePosixPath(path).name.lower() in _PROTECTED_NAMES
        ):
            paths.add(path)
    return sorted(paths)


def _validate_request(request: Mapping[str, Any]) -> tuple[dict[str, str], str]:
    if not isinstance(request, Mapping):
        raise HeldoutSandboxError("sandbox request must be a JSON object")
    task = request.get("task")
    if not isinstance(task, Mapping) or set(task) != _TASK_FIELDS:
        raise HeldoutSandboxError("sandbox accepts exactly the five public manifest fields")
    if any(
        not isinstance(task.get(field), str) or not task[field].strip() for field in _TASK_FIELDS
    ):
        raise HeldoutSandboxError("manifest fields must be non-empty strings")
    if task["split"] != "held_out" or request.get("allowed_feedback") != "existing-base-tests-only":
        raise HeldoutSandboxError("held-out feedback scope must be existing-base-tests-only")
    if not _SAFE_INSTANCE_ID.fullmatch(task["instance_id"]):
        raise HeldoutSandboxError("instance_id contains unsafe path characters")
    if not _SAFE_COMMIT.fullmatch(task["base_commit"]):
        raise HeldoutSandboxError("base_commit must be a lowercase SHA-1 commit")
    patch = request.get("patch")
    if not isinstance(patch, str):
        raise HeldoutSandboxError("patch must be a string")
    return dict(task), patch


def _image_for_task(dataset: str | Path, task: Mapping[str, str]) -> str:
    dataset_path = Path(dataset).resolve()
    try:
        lines = dataset_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise HeldoutSandboxError(f"cannot read local dataset: {exc}") from exc
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise HeldoutSandboxError(f"invalid local dataset JSONL: {exc}") from exc
        if record.get("instance_id") != task["instance_id"]:
            continue
        # Select benchmark environment metadata only. Official solution and test
        # fields are deliberately not read, copied, or exposed to candidate search.
        selected = {key: record.get(key) for key in ("repo", "base_commit", "image")}
        if selected["repo"] != task["repo"] or selected["base_commit"] != task["base_commit"]:
            raise HeldoutSandboxError("dataset environment metadata does not match the task")
        image = selected["image"]
        if not isinstance(image, str) or not _SAFE_IMAGE.fullmatch(image):
            raise HeldoutSandboxError("dataset image reference is missing or unsafe")
        return image
    raise HeldoutSandboxError("instance_id was not found in the local dataset")


def _existing_test_paths(problem_statement: str) -> list[str]:
    paths: list[str] = []
    for match in _TEST_PATH.finditer(problem_statement):
        path = match.group(0).rstrip(".,);]")
        if _safe_relative(path) and path not in paths:
            paths.append(path)
        if len(paths) == 5:
            break
    return paths


def _changed_python_paths(patch: str) -> list[str]:
    paths: list[str] = []
    for patched_file in PatchSet(patch):
        for path in {patched_file.path, patched_file.source_file}:
            candidate = PurePosixPath(path)
            if (
                path != "/dev/null"
                and _safe_relative(path)
                and candidate.suffix == ".py"
                and path not in paths
            ):
                paths.append(path)
    return paths


def _existing_test_command(
    problem_statement: str, changed_paths: list[str]
) -> tuple[str, list[str]]:
    test_paths = _existing_test_paths(problem_statement)
    if test_paths:
        return (
            shlex.join(["python", "-m", "pytest", "-q", "--maxfail=5", *test_paths]),
            test_paths,
        )
    if changed_paths:
        return (
            shlex.join(["python", "-m", "compileall", "-q", *changed_paths]),
            [],
        )
    return "python -c " + shlex.quote("print('No existing base tests or Python changes')"), []


def _docker_command(
    patch_dir: Path,
    *,
    image: str,
    base_commit: str,
    test_command: str,
    timeout: int,
) -> list[str]:
    script = (
        "set -o pipefail\n"
        f"if ! git cat-file -e {shlex.quote(base_commit + '^{commit}')}; then\n"
        f'  echo "BASE_COMMIT_MISSING: {base_commit}"\n'
        "  exit 90\n"
        "fi\n"
        "if ! git apply --check /realfix/patch.diff; then\n"
        "  echo PATCH_FAILED\n  exit 91\n"
        "fi\n"
        "if ! git apply /realfix/patch.diff; then\n"
        "  echo PATCH_FAILED\n  exit 91\n"
        "fi\n"
        f"timeout {timeout} {test_command}\n"
    )
    return [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--memory",
        "4g",
        "--cpus",
        "4",
        "-v",
        f"{patch_dir}:/realfix:ro",
        "-w",
        "/testbed",
        image,
        "bash",
        "-lc",
        script,
    ]


def _feedback(
    *,
    task: Mapping[str, str],
    command: str,
    returncode: int,
    output: str,
    failed_tests: int,
    error_tests: int,
    test_paths: list[str],
) -> str:
    failed_names = re.findall(r"^FAILED\s+([^\n]+)", output, flags=re.MULTILINE)
    error_names = re.findall(r"^ERROR\s+([^\n]+)", output, flags=re.MULTILINE)
    lines = [
        f"base_commit={task['base_commit']}",
        f"existing_test_command={command}",
        "mentioned_existing_tests=" + (", ".join(test_paths) if test_paths else "none"),
        f"returncode={returncode}",
        f"failed_tests={failed_tests}",
        f"error_tests={error_tests}",
        "failed_test_names=" + (", ".join(failed_names[:30]) if failed_names else "none"),
        "error_test_names=" + (", ".join(error_names[:30]) if error_names else "none"),
        "output_tail:",
        output[-2400:],
    ]
    return "\n".join(lines)[-3900:]


def evaluate_request(
    request: Mapping[str, Any],
    *,
    dataset: str | Path,
    work_root: str | Path,
    timeout: int = 600,
    docker_command: tuple[str, ...] = ("docker",),
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Evaluate one held-out patch using existing base tests only."""
    task, patch = _validate_request(request)
    try:
        protected = _protected_paths(patch) if patch.strip() else []
    except UnidiffParseError as exc:
        return {
            "admissible": False,
            "failed_tests": 0,
            "error_tests": 1,
            "feedback": f"Invalid unified diff: {exc}",
            "protected_paths": [],
        }
    if protected:
        return {
            "admissible": False,
            "failed_tests": 0,
            "error_tests": 0,
            "feedback": "Protected evaluation paths were modified; held-out container skipped.",
            "protected_paths": protected,
        }
    if not patch.strip():
        return {
            "admissible": True,
            "failed_tests": 1,
            "error_tests": 0,
            "feedback": "Empty patch; held-out container execution skipped.",
            "protected_paths": [],
        }
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise HeldoutSandboxError("timeout must be a positive integer")

    digest = hashlib.sha256((task["instance_id"] + "\0" + patch).encode("utf-8")).hexdigest()
    # Keep artifact paths usable on Windows hosts as well as WSL/Linux.
    work_dir = Path(work_root).resolve() / task["instance_id"] / digest[:24]
    work_dir.mkdir(parents=True, exist_ok=True)
    patch_path = work_dir / "patch.diff"
    encoded_patch = patch.encode("utf-8")
    if patch_path.exists():
        # Older Windows runs wrote text mode and converted LF to CRLF. Treat
        # that as the same candidate after newline normalization.
        existing = patch_path.read_bytes().replace(b"\r\n", b"\n")
        if existing != encoded_patch:
            raise HeldoutSandboxError("existing candidate artifact conflicts with patch digest")
    patch_path.write_bytes(encoded_patch)
    image = _image_for_task(dataset, task)
    test_command, test_paths = _existing_test_command(
        task["problem_statement"], _changed_python_paths(patch)
    )
    command = [
        *(docker_command or ("docker",)),
        *_docker_command(
            work_dir,
            image=image,
            base_commit=task["base_commit"],
            test_command=test_command,
            timeout=timeout,
        )[1:],
    ]
    try:
        completed = runner(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout + 60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HeldoutSandboxError(f"held-out sandbox execution failed: {exc}") from exc
    if not isinstance(completed.returncode, int):
        raise HeldoutSandboxError("held-out sandbox returned no exit status")
    output = ((completed.stdout or "") + (completed.stderr or ""))[-12000:]
    if completed.returncode == 90:
        raise HeldoutSandboxError(
            f"held-out image is not at the requested base commit: {output[-1000:]}"
        )
    if completed.returncode == 91:
        return {
            "admissible": False,
            "failed_tests": 0,
            "error_tests": 1,
            "feedback": "Candidate patch failed git apply in the held-out base image.",
            "protected_paths": [],
        }
    if completed.returncode == 124:
        raise HeldoutSandboxError("existing base test command timed out in the held-out container")

    failed_tests = len(re.findall(r"^FAILED(?:\s|\[)", output, flags=re.MULTILINE))
    error_tests = len(re.findall(r"^ERROR(?:\s|\[)", output, flags=re.MULTILINE))
    if completed.returncode != 0 and not test_paths:
        admissible = False
        error_tests = max(1, error_tests)
    else:
        admissible = True
        if completed.returncode != 0 and failed_tests == 0 and error_tests == 0:
            failed_tests = 1

    return {
        "admissible": admissible,
        "failed_tests": failed_tests,
        "error_tests": error_tests,
        "feedback": _feedback(
            task=task,
            command=test_command,
            returncode=completed.returncode,
            output=output,
            failed_tests=failed_tests,
            error_tests=error_tests,
            test_paths=test_paths,
        ),
        "protected_paths": [],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--work-root", required=True)
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()
    try:
        result = evaluate_request(
            json.load(sys.stdin),
            dataset=args.dataset,
            work_root=args.work_root,
            timeout=args.timeout,
        )
    except (HeldoutSandboxError, json.JSONDecodeError) as exc:
        print(f"held-out sandbox error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
