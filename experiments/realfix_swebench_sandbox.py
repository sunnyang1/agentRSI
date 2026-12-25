"""Official SWE-bench Docker feedback for development RealFix candidates.

Run this module inside Linux so the official ``eval.sh`` keeps LF line endings.
The command accepts one ExternalSandboxEvaluator request on stdin and emits one
JSON Evaluation on stdout. Harness output is captured into an audit log instead.
Only development tasks are supported: held-out official test feedback is refused.

A request with ``"mode": "smoke"`` runs the pre-submit smoke check instead:
it applies the patch in the sandbox container and imports each touched Python
module, at the base commit and after the patch, then runs the test files
covering the touched modules at base and after the patch, rejecting only
new failures. Smoke mode applies no test patch and runs no official scoring,
so it is allowed for both dev and held-out tasks.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from unidiff import PatchSet
from unidiff.errors import UnidiffParseError

from experiments.realfix.smoke_checks import (
    DEFAULT_TEST_TIMEOUT_SECONDS,
    ContainerRunner,
    PrepareRepo,
    SmokeInfraError,
    TestRunner,
    evaluate_smoke_request,
)

_TASK_FIELDS = {"instance_id", "repo", "problem_statement", "base_commit", "split"}
_SAFE_INSTANCE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_PROTECTED_COMPONENTS = {"test", "tests", ".github", "eval", "evaluation", "governance"}
_PROTECTED_NAMES = {"eval.sh", "swebench.yaml", "swebench.yml"}


class OfficialSandboxError(ValueError):
    """The sandbox cannot produce a trustworthy development evaluation."""


def _protected_path(path: str) -> bool:
    candidate = PurePosixPath(path)
    return (
        candidate.is_absolute()
        or ".." in candidate.parts
        or any(part.lower() in _PROTECTED_COMPONENTS for part in candidate.parts[:-1])
        or candidate.name.lower() in _PROTECTED_NAMES
    )


def _protected_paths(patch: str) -> list[str]:
    paths: set[str] = set()
    for patched_file in PatchSet(patch):
        path = patched_file.path
        if _protected_path(path):
            paths.add(path)
    return sorted(paths)


def _validate_request(request: Mapping[str, Any]) -> tuple[dict[str, str], str, str]:
    if not isinstance(request, Mapping):
        raise OfficialSandboxError("sandbox request must be a JSON object")
    task = request.get("task")
    if not isinstance(task, Mapping) or set(task) != _TASK_FIELDS:
        raise OfficialSandboxError("sandbox accepts exactly the five public manifest fields")
    if any(
        not isinstance(task.get(field), str) or not task[field].strip() for field in _TASK_FIELDS
    ):
        raise OfficialSandboxError("manifest fields must be non-empty strings")
    if task["split"] not in {"dev", "held_out"}:
        raise OfficialSandboxError("manifest task split must be dev or held_out")
    mode = request.get("mode", "eval")
    if mode not in ("eval", "smoke"):
        raise OfficialSandboxError(f"unknown sandbox mode {mode!r}")
    if mode == "smoke":
        # Smoke mode runs no tests, so both splits are allowed; the feedback
        # level only records which split the request came from.
        if request.get("allowed_feedback") not in (
            "dev-container-feedback",
            "existing-base-tests-only",
        ):
            raise OfficialSandboxError("smoke mode requires a known allowed_feedback value")
    elif task["split"] != "dev" or request.get("allowed_feedback") != "dev-container-feedback":
        raise OfficialSandboxError("held-out official test feedback is not supported")
    if not _SAFE_INSTANCE_ID.fullmatch(task["instance_id"]):
        raise OfficialSandboxError("instance_id contains unsafe path characters")
    patch = request.get("patch")
    if not isinstance(patch, str):
        raise OfficialSandboxError("patch must be a string")
    return dict(task), patch, mode


@contextlib.contextmanager
def _force_lf_script_writes() -> Iterator[None]:
    """Force LF line endings on shell scripts and patches written by the harness.

    ``swebench.harness.run_evaluation`` writes ``eval.sh`` and ``patch.diff``
    with ``Path.write_text(...)`` and no ``newline`` argument. On Windows the
    default text mode translates ``\\n`` to ``\\r\\n``, so the in-container bash
    script fails with ``set: pipefail\\r: invalid option name`` and
    ``cd $'/testbed\\r'`` (see run1 ``smoke-verify-v3-run``). This adapter is
    documented to run on Linux, but development runs also use it from a Windows
    host; the override keeps those two file kinds LF regardless of host OS.

    Scope is limited to the harness invocation: only ``.sh`` and ``.diff``
    writes are patched, JSON/results artifacts are untouched, and the original
    method is restored in ``finally``. The smoke path does not call the harness
    and is therefore unaffected.
    """
    original = Path.write_text

    def write_text_lf(
        self: Path,
        data: str,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> int:
        if self.suffix in {".sh", ".diff"} and newline is None:
            newline = "\n"
        return original(self, data, encoding=encoding, errors=errors, newline=newline)

    Path.write_text = write_text_lf  # type: ignore[assignment]
    try:
        yield
    finally:
        Path.write_text = original  # type: ignore[assignment]


def _default_runner(**kwargs) -> None:
    from swebench.harness.run_evaluation import main

    main(**kwargs)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OfficialSandboxError(f"cannot read official artifact {path}: {exc}") from exc


def _feedback(detail: Mapping[str, Any], results: Mapping[str, Any], instance_dir: Path) -> str:
    status = detail["tests_status"]
    failed = [
        *status["FAIL_TO_PASS"]["failure"],
        *status["PASS_TO_PASS"]["failure"],
    ]
    lines = [
        f"resolved={detail['resolved']}",
        (
            "official_counts="
            f"resolved:{results['resolved_instances']},"
            f"unresolved:{results['unresolved_instances']},"
            f"errors:{results['error_instances']}"
        ),
        "failed_tests=" + (", ".join(failed[:30]) if failed else "none"),
    ]
    if len(failed) > 30:
        lines.append(f"additional_failed_tests={len(failed) - 30}")
    output_path = instance_dir / "test_output.txt"
    if output_path.is_file():
        lines.append(
            "test_output_tail:\n"
            + output_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        )
    return "\n".join(lines)[-3900:]


def evaluate_request(
    request: Mapping[str, Any],
    *,
    dataset: str | Path,
    model_name: str,
    work_root: str | Path,
    timeout: int = 1800,
    smoke_test_timeout: float = DEFAULT_TEST_TIMEOUT_SECONDS,
    runner: Callable[..., None] | None = None,
    container_runner: ContainerRunner | None = None,
    test_runner: TestRunner | None = None,
    prepare_repo: PrepareRepo | None = None,
) -> dict[str, Any]:
    """Evaluate one development patch and return the external sandbox JSON schema.

    A request with ``"mode": "smoke"`` runs the two-stage pre-submit smoke
    check (import check, then base-test run) instead of the official
    evaluation; it is allowed for both splits. Each container test run in the
    smoke check gets ``smoke_test_timeout`` seconds.
    """
    task, patch, mode = _validate_request(request)
    if mode == "smoke":
        try:
            return evaluate_smoke_request(
                task,
                patch,
                dataset=dataset,
                work_root=work_root,
                timeout=timeout,
                test_timeout=smoke_test_timeout,
                container_runner=container_runner,
                test_runner=test_runner,
                prepare_repo=prepare_repo,
            )
        except SmokeInfraError as exc:
            raise OfficialSandboxError(str(exc)) from exc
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
            "feedback": "Protected evaluation paths were modified; container execution skipped.",
            "protected_paths": protected,
        }
    if not patch.strip():
        return {
            "admissible": True,
            "failed_tests": 1,
            "error_tests": 0,
            "feedback": "Empty patch; official container execution skipped.",
            "protected_paths": [],
        }
    if not isinstance(model_name, str) or not model_name.strip():
        raise OfficialSandboxError("model_name must be a non-empty string")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise OfficialSandboxError("timeout must be a positive integer")

    dataset_path = Path(dataset).resolve()
    digest = hashlib.sha256((task["instance_id"] + "\0" + patch).encode("utf-8")).hexdigest()
    # 16 hex chars are ample for a per-candidate cache key and keep the official
    # harness log path under the Windows MAX_PATH limit.
    run_id = f"rs-{digest[:16]}"
    # Keep artifact paths usable on Windows hosts as well as WSL/Linux.
    work_dir = Path(work_root).resolve() / task["instance_id"] / digest[:24]
    predictions_path = work_dir / "predictions.jsonl"
    log_dir = work_dir / "logs" / "evaluation" / run_id
    results_path = log_dir / "results.json"

    if not results_path.exists():
        work_dir.mkdir(parents=True, exist_ok=True)
        prediction = {
            "instance_id": task["instance_id"],
            "model_name_or_path": model_name,
            "model_patch": patch,
        }
        predictions_path.write_text(
            json.dumps(prediction, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        (work_dir / "request.json").write_text(
            json.dumps(request, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        execute = runner or _default_runner
        previous = Path.cwd()
        harness_output = io.StringIO()
        try:
            os.chdir(work_dir)
            with (
                contextlib.redirect_stdout(harness_output),
                contextlib.redirect_stderr(harness_output),
                _force_lf_script_writes(),
            ):
                execute(
                    dataset_name=str(dataset_path),
                    split="test",
                    instance_ids=[task["instance_id"]],
                    predictions_path=str(predictions_path.resolve()),
                    max_workers=1,
                    open_file_limit=4096,
                    run_id=run_id,
                    timeout=timeout,
                    rewrite_reports=False,
                    modal=False,
                    task_repo=None,
                )
        except Exception as exc:
            (work_dir / "harness.log").write_text(harness_output.getvalue(), encoding="utf-8")
            raise OfficialSandboxError(f"official harness failed: {exc}") from exc
        finally:
            os.chdir(previous)
        (work_dir / "harness.log").write_text(harness_output.getvalue(), encoding="utf-8")

    results = _read_json(results_path)
    if results.get("infra_failure_instances", 0):
        raise OfficialSandboxError("official harness reported an infrastructure failure")
    if results.get("error_instances", 0):
        return {
            "admissible": False,
            "failed_tests": 0,
            "error_tests": results["error_instances"],
            "feedback": "Official harness could not apply or evaluate the candidate patch.",
            "protected_paths": [],
        }

    instance_dirs = [path for path in log_dir.glob(f"*/{task['instance_id']}") if path.is_dir()]
    if len(instance_dirs) != 1:
        raise OfficialSandboxError("official per-instance report directory is missing or ambiguous")
    instance_dir = instance_dirs[0]
    report = _read_json(instance_dir / "report.json")
    try:
        detail = report[task["instance_id"]]
        if detail.get("infra_failure"):
            raise OfficialSandboxError("official instance reported an infrastructure failure")
        applied = bool(detail.get("patch_successfully_applied"))
    except (KeyError, TypeError) as exc:
        raise OfficialSandboxError(f"invalid official instance report: {exc}") from exc

    if not applied:
        # An unapplied patch has no tests_status block; that is a model failure.
        return {
            "admissible": False,
            "failed_tests": 0,
            "error_tests": 1,
            "feedback": (
                "Official harness could not apply the candidate patch at the base commit."
            ),
            "protected_paths": [],
        }

    status = detail.get("tests_status")
    if not isinstance(status, Mapping):
        raise OfficialSandboxError("official report is missing tests_status for an applied patch")
    try:
        failed_tests = len(status["FAIL_TO_PASS"]["failure"]) + len(
            status["PASS_TO_PASS"]["failure"]
        )
    except (KeyError, TypeError) as exc:
        raise OfficialSandboxError(f"invalid tests_status in official report: {exc}") from exc

    return {
        "admissible": True,
        "failed_tests": failed_tests,
        "error_tests": 0,
        "feedback": _feedback(detail, results, instance_dir),
        "protected_paths": [],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--model-name", required=True)
    parser.add_argument("--work-root", required=True)
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()
    try:
        request = json.load(sys.stdin)
        result = evaluate_request(
            request,
            dataset=args.dataset,
            model_name=args.model_name,
            work_root=args.work_root,
            timeout=args.timeout,
        )
    except (OfficialSandboxError, json.JSONDecodeError) as exc:
        print(f"official sandbox error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
