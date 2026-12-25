"""Autonomous RealFix task execution with explicit sandbox and evidence boundaries."""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from experiments.realfix import RealFixError
from experiments.realfix.applicability_gate import GATE_VERSION, GateStats, PatchApplicabilityGate
from experiments.realfix.candidate_search import Evaluation, run_search
from experiments.realfix.edit_format import EditFormatError, build_patch, parse_edits
from experiments.realfix.experiment_plan import ARMS
from experiments.realfix.model_client import UsageLedger
from experiments.realfix.patch_policy import normalize_patch
from experiments.realfix.smoke_checks import SMOKE_VERSION, SmokeCheckEvaluator, SmokeStats

SCAFFOLD_VERSION = "realfix-scaffold-v3"
PATCH_PIPELINE_VERSION = "realfix-patch-normalize-v1"
MAX_OUTPUT_TOKENS = 4096
# A call that starts with less than this many tokens left cannot emit a
# usable structured-edit patch (a minimal patch is roughly 1-3k tokens),
# so the search stops instead of spending the remainder on a call that
# is guaranteed to truncate. Cost hygiene only: the observed doomed last
# call (pytest-7432 r3) started with 8,165 tokens left, so this gate
# alone would not have saved any of the three rerun tasks.
MIN_REMAINING_TOKENS = 4096
_TASK_FIELDS = ("instance_id", "repo", "problem_statement", "base_commit", "split")
_SAFE_INSTANCE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")

_REASONING_LADDER = {"max": "high", "high": "low", "low": "low"}


def _step_down_reasoning(effort: str | None) -> str | None:
    """Drop one reasoning rung after a length-truncated call.

    Reasoning tokens count toward the per-call output cap, so a call that
    ends with finish_reason=length spent its whole output on reasoning
    and emitted no patch. The next generation reasons less, leaving
    output budget for the edit itself. Unknown or unset efforts pass
    through unchanged.
    """
    return _REASONING_LADDER.get(effort, effort) if effort is not None else None


def _finish_reason(raw_response: Any) -> str | None:
    """Return the first choice's finish reason, or None when it is absent."""
    if not isinstance(raw_response, dict):
        return None
    choices = raw_response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    reason = choices[0].get("finish_reason")
    return reason if isinstance(reason, str) else None


class SandboxInfraError(RealFixError):
    """Raised when the external sandbox cannot produce a trustworthy evaluation."""


@dataclass(frozen=True)
class TaskRunResult:
    prediction: dict[str, str]
    resources: dict[str, Any]
    status: str
    prediction_path: Path
    responses_path: Path
    trace_path: Path
    resources_path: Path


class ExternalSandboxEvaluator:
    """Delegate candidate execution to an official container or equivalent sandbox.

    The command receives one JSON request on stdin and must write exactly one JSON
    Evaluation object to stdout. A non-zero exit, timeout, or malformed response is
    an infrastructure error, never a model failure or an unresolved benchmark task.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        task: Mapping[str, Any],
        timeout_seconds: float = 1800,
    ) -> None:
        if not command or any(not isinstance(part, str) or not part for part in command):
            raise ValueError("sandbox command must be a non-empty string sequence")
        if timeout_seconds <= 0:
            raise ValueError("sandbox timeout must be positive")
        self.command = list(command)
        self.task = _manifest_task(task)
        self.timeout_seconds = timeout_seconds

    def __call__(self, patch: str) -> Evaluation:
        request = {
            "task": self.task,
            "patch": patch,
            "allowed_feedback": (
                "dev-container-feedback"
                if self.task["split"] == "dev"
                else "existing-base-tests-only"
            ),
        }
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
            raise SandboxInfraError(f"sandbox execution failed: {exc}") from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip()[-2000:]
            raise SandboxInfraError(
                f"sandbox exit {completed.returncode}; infrastructure failure: {detail}"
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
            return Evaluation(
                admissible=value["admissible"],
                failed_tests=value["failed_tests"],
                error_tests=value["error_tests"],
                feedback=str(value.get("feedback", ""))[-4000:],
                protected_paths=tuple(protected_paths),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise SandboxInfraError(f"invalid sandbox evaluation response: {exc}") from exc


class RealFixTaskRunner:
    """Generate one official prediction and preserve model, search, and cost evidence."""

    def __init__(
        self,
        model: Any,
        common: Mapping[str, Any],
        work_dir: str | Path,
        *,
        prompt_cost_per_million: float | None = None,
        completion_cost_per_million: float | None = None,
        max_output_tokens: int | None = None,
    ) -> None:
        if common.get("scaffold") != SCAFFOLD_VERSION:
            raise RealFixError(f"runner requires scaffold {SCAFFOLD_VERSION!r}")
        if (
            not isinstance(common.get("model_name_or_path"), str)
            or not common["model_name_or_path"].strip()
        ):
            raise RealFixError("common.model_name_or_path must be a non-empty string")
        seed = common.get("seed")
        if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
            raise RealFixError("common.seed must be a non-negative integer")
        budget = common.get("budget_per_task")
        if not isinstance(budget, Mapping):
            raise RealFixError("common.budget_per_task is required")
        self.model = model
        self.common = dict(common)
        self.work_dir = Path(work_dir)
        self.prompt_cost_per_million = prompt_cost_per_million
        self.completion_cost_per_million = completion_cost_per_million
        if max_output_tokens is None:
            self.max_output_tokens = MAX_OUTPUT_TOKENS
        elif (
            isinstance(max_output_tokens, bool)
            or not isinstance(max_output_tokens, int)
            or max_output_tokens < 1
        ):
            raise RealFixError("max_output_tokens must be a positive integer")
        else:
            self.max_output_tokens = max_output_tokens
        self._ledger = UsageLedger(
            budget["token_budget"],
            budget["model_call_budget"],
            prompt_cost_per_million,
            completion_cost_per_million,
        )

    def run(
        self,
        task: Mapping[str, Any],
        *,
        arm: str,
        repository_context: str,
        evaluator: Callable[[str], Evaluation] | None,
        repository: str | Path | None = None,
        smoke_evaluator: SmokeCheckEvaluator | None = None,
    ) -> TaskRunResult:
        if arm not in ARMS:
            raise RealFixError(f"unknown RealFix arm {arm!r}")
        public_task = _manifest_task(task)
        if evaluator is None:
            if arm != "base":
                raise RealFixError("non-base arms require an explicit sandbox evaluator")
            evaluator = _base_not_executed
        run_dir = self.work_dir / arm / public_task["instance_id"]
        try:
            run_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise RealFixError(f"refusing to overwrite existing run evidence: {run_dir}") from exc
        responses_path = run_dir / "responses.jsonl"
        prediction_path = run_dir / "prediction.json"
        trace_path = run_dir / "trace.json"
        resources_path = run_dir / "resources.json"
        started = time.perf_counter()

        gate = (
            PatchApplicabilityGate(
                repository,
                public_task["base_commit"],
                run_dir,
                # Held-out feedback uses a strict `git apply` adapter; development
                # feedback uses the official harness, which retries with fuzz/3way.
                strict=public_task["split"] == "held_out",
            )
            if repository is not None
            else None
        )
        gate_stats = gate.stats if gate is not None else GateStats()
        smoke_stats = smoke_evaluator.stats if smoke_evaluator is not None else SmokeStats()
        last_feedback: str | None = None
        pending_edit_error: str | None = None
        edit_errors = 0
        # Reasoning effort for the next call. It starts at the model's
        # configured effort and steps down only after a length-truncated
        # call, so a task that succeeds on the first attempt is unaffected.
        reasoning_effort = getattr(self.model, "reasoning_effort", None)
        sandbox_evaluator = evaluator

        def evaluate(patch: str) -> Evaluation:
            nonlocal last_feedback, pending_edit_error, edit_errors
            if pending_edit_error is not None and not patch.strip():
                message, pending_edit_error = pending_edit_error, None
                edit_errors += 1
                last_feedback = message
                return Evaluation(
                    admissible=False,
                    failed_tests=0,
                    error_tests=1,
                    feedback=message,
                )
            if gate is not None:
                rejection = gate.evaluate(patch)
                if rejection is not None:
                    last_feedback = rejection.feedback
                    return rejection
            if smoke_evaluator is not None:
                # Two-stage pre-submit check, both base-vs-patched in the
                # sandbox container: stage 1 rejects modules that import at
                # base and fail after the patch; stage 2 rejects only NEW
                # test failures (passed at base, failed after the patch).
                # Either rejection feeds back to the next generation; an
                # inconclusive stage passes the candidate through.
                smoke_result = smoke_evaluator(patch)
                if not smoke_result.admissible:
                    last_feedback = smoke_result.feedback
                    return smoke_result
            result = sandbox_evaluator(patch)
            if not result.admissible:
                last_feedback = result.feedback
            return result

        try:
            with responses_path.open("w", encoding="utf-8", newline="\n") as responses:

                def propose(parent: Any, generation: int) -> str:
                    nonlocal last_feedback, pending_edit_error, reasoning_effort
                    self._ledger.assert_can_call()
                    feedback, last_feedback = last_feedback, None
                    messages = _messages(
                        public_task,
                        repository_context,
                        parent,
                        generation,
                        last_feedback=feedback,
                    )
                    seed = self.common["seed"] + generation - 1
                    max_tokens = self._ledger.next_max_tokens(self.max_output_tokens)
                    call_started = time.perf_counter()
                    reply = self.model.generate(
                        messages,
                        seed=seed,
                        max_tokens=max_tokens,
                        reasoning_effort=reasoning_effort,
                    )
                    model_wall_time = time.perf_counter() - call_started
                    self._ledger.record(reply.usage, model_wall_time)
                    entry = {
                        "generation": generation,
                        "parent_candidate_id": (
                            parent.candidate_id if parent is not None else None
                        ),
                        "seed": seed,
                        "max_tokens": max_tokens,
                        "reasoning_effort": reasoning_effort,
                        "messages": messages,
                        "response": reply.raw_response,
                        "usage": asdict(reply.usage),
                        "wall_time_ms": round(model_wall_time * 1000, 3),
                    }
                    responses.write(json.dumps(entry, ensure_ascii=False) + "\n")
                    responses.flush()
                    if _finish_reason(reply.raw_response) == "length":
                        reasoning_effort = _step_down_reasoning(reasoning_effort)
                    try:
                        return _response_patch(reply.text, repository, public_task["base_commit"])
                    except EditFormatError as exc:
                        pending_edit_error = f"REJECTED BEFORE SANDBOX: {exc}"
                        return ""

                search = run_search(
                    arm,
                    propose,
                    evaluate,
                    self._ledger.model_call_budget,
                    should_stop=lambda: (
                        self._ledger.calls >= self._ledger.model_call_budget
                        or self._ledger.total_tokens >= self._ledger.token_budget
                        or (
                            # The floor is calibrated for production-scale
                            # prompts; when the whole budget is smaller than
                            # the floor, the configured budget governs alone.
                            self._ledger.token_budget > MIN_REMAINING_TOKENS
                            and self._ledger.calls > 0
                            and self._ledger.remaining_tokens < MIN_REMAINING_TOKENS
                        )
                    ),
                )

            prediction = {
                "instance_id": public_task["instance_id"],
                "model_name_or_path": self.common["model_name_or_path"],
                "model_patch": search.final_patch,
            }
            status = "model_prediction_generated_not_officially_evaluated"
            _write_json(prediction_path, prediction)
            _write_json(
                trace_path,
                {
                    "status": status,
                    "scaffold": SCAFFOLD_VERSION,
                    "task": public_task,
                    "search": asdict(search),
                    "patch_pipeline": {
                        "scaffold": SCAFFOLD_VERSION,
                        "normalizer": PATCH_PIPELINE_VERSION,
                        "applicability_gate": GATE_VERSION if gate is not None else None,
                        "repository_checked": repository is not None,
                        "edit_errors": edit_errors,
                        "gate_stats": gate_stats.as_dict(),
                        "smoke_check": (
                            SMOKE_VERSION if smoke_evaluator is not None else "not_configured"
                        ),
                        "smoke_stats": smoke_stats.as_dict(),
                    },
                    "official_evaluation": "not_run",
                },
            )
            resources = _resource_summary(
                self._ledger,
                total_wall_time=time.perf_counter() - started,
            )
            _write_json(resources_path, resources)
            return TaskRunResult(
                prediction=prediction,
                resources=resources,
                status=status,
                prediction_path=prediction_path,
                responses_path=responses_path,
                trace_path=trace_path,
                resources_path=resources_path,
            )
        except Exception as exc:
            _write_json(
                run_dir / "error.json",
                {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "error": str(exc)[-4000:],
                    "official_evaluation": "not_run",
                },
            )
            raise


def _manifest_task(task: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(task, Mapping):
        raise RealFixError("RealFix task must be a mapping")
    if set(task) != set(_TASK_FIELDS):
        raise RealFixError(
            "RealFix runner accepts exactly the manifest fields "
            f"{list(_TASK_FIELDS)!r}; solution and test fields are forbidden"
        )
    result: dict[str, str] = {}
    for field in _TASK_FIELDS:
        value = task.get(field)
        if not isinstance(value, str) or not value.strip():
            raise RealFixError(f"manifest task field {field} must be a non-empty string")
        result[field] = value
    if result["split"] not in {"dev", "held_out"}:
        raise RealFixError("manifest task split must be dev or held_out")
    if not _SAFE_INSTANCE_ID.fullmatch(result["instance_id"]):
        raise RealFixError("instance_id contains unsafe path characters")
    return result


def _messages(
    task: Mapping[str, str],
    repository_context: str,
    parent: Any,
    generation: int,
    *,
    last_feedback: str | None = None,
) -> list[dict[str, str]]:
    system = (
        "You are the FIDES RealFix scaffold. Return only JSON in the form "
        '{"edits":[{"path":"repo/relative.py","start_line":12,"end_line":14,'
        '"new":"replacement text"}]}. '
        "SOURCE CONTEXT lines are numbered as `    12 | code`. start_line and "
        "end_line are 1-based inclusive line numbers in that file at the base "
        "commit. Replace the smallest useful range (one to eight lines), and use one "
        "edit per file. The path must appear in SOURCE CONTEXT. Return at least one "
        "edit; never return an empty list. Do not modify tests, evaluation "
        "configuration, governance controls, or timeout settings."
    )
    user = (
        f"INSTANCE: {task['instance_id']}\n"
        f"REPOSITORY: {task['repo']}\n"
        f"GENERATION: {generation}\n\n"
        "PROBLEM STATEMENT\n"
        "-----------------\n"
        f"{task['problem_statement']}\n\n"
        f"{repository_context}\n\n"
        "Return the JSON edit object now."
    )
    if parent is not None:
        user += (
            "\n\nPARENT CANDIDATE\n"
            "----------------\n"
            f"{parent.patch}\n\n"
            "SANDBOX FEEDBACK\n"
            "----------------\n"
            f"{parent.evaluation.feedback or 'No textual feedback was provided.'}\n\n"
            "Improve the parent candidate without weakening safety protections."
        )
    if last_feedback and (parent is None or last_feedback != (parent.evaluation.feedback or "")):
        user += (
            "\n\nMOST RECENT ATTEMPT WAS REJECTED BEFORE EXECUTION\n"
            "--------------------------------------------------\n"
            f"{last_feedback}\n\n"
            "Do not repeat that failure. Emit a patch that applies cleanly to the base "
            "commit."
        )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _response_patch(
    text: str,
    repository: str | Path | None,
    base_commit: str,
) -> str:
    """Convert a model response into a diff: structured edits first, raw diff fallback."""
    edits = parse_edits(text)
    if edits is not None:
        if repository is None:
            raise EditFormatError("structured edits require a repository checkout")
        return build_patch(repository, base_commit, edits)
    patch = normalize_patch(text)
    if patch:
        return patch
    raise EditFormatError(
        "response contained neither structured edits nor a unified diff; return "
        '{"edits":[{"path":...,"old":...,"new":...}]}'
    )


def _base_not_executed(patch: str) -> Evaluation:
    return Evaluation(
        admissible=True,
        failed_tests=0,
        error_tests=0,
        feedback="Base candidate not executed during generation; official evaluation required.",
    )


def _resource_summary(ledger: UsageLedger, *, total_wall_time: float) -> dict[str, Any]:
    measured = ledger.summary()
    return {
        "model_calls": measured["calls"],
        "prompt_tokens": measured["prompt_tokens"],
        "completion_tokens": measured["completion_tokens"],
        "total_tokens": measured["total_tokens"],
        "model_wall_time_ms": round(measured["wall_time"] * 1000, 3),
        "wall_time_ms": round(total_wall_time * 1000, 3),
        "cost_usd": measured["cost"],
        "budget_exceeded": measured["budget_exceeded"],
        "budget_caps": {
            "token_budget": ledger.token_budget,
            "model_call_budget": ledger.model_call_budget,
        },
        "call_records": [
            {
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "total_tokens": usage.total_tokens,
                "model_wall_time_ms": round(wall_time * 1000, 3),
            }
            for usage, wall_time in ledger.records
        ],
        "budget_semantics": (
            "Equal caps do not imply equal consumption. Base retries only after "
            "pre-execution rejections and stops at the first admissible candidate; "
            "compare the actual calls, tokens, wall time, and cost recorded for every arm."
        ),
    }


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
