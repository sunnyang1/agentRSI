"""Offline tests for the minimal RealFix model execution and evidence boundary."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from experiments.realfix.candidate_search import Evaluation
from experiments.realfix.model_client import ModelReply, ModelUsage
from experiments.realfix.repair_runner import (
    MIN_REMAINING_TOKENS,
    ExternalSandboxEvaluator,
    RealFixTaskRunner,
    SandboxInfraError,
    _finish_reason,
    _step_down_reasoning,
)
from experiments.realfix.smoke_checks import SMOKE_VERSION, SmokeStats
from tests.realfix.support import MISSING_PATH_PATCH, VALID_PATCH, make_repository


def _task(split: str = "dev") -> dict[str, str]:
    return {
        "instance_id": "owner__project-1",
        "repo": "owner/project",
        "problem_statement": "Fix the parser without changing tests.",
        "base_commit": "a" * 40,
        "split": split,
    }


def _common(calls: int = 3, tokens: int = 1000) -> dict:
    return {
        "model_name_or_path": "model-x",
        "scaffold": "realfix-scaffold-v3",
        "seed": 7,
        "budget_per_task": {"token_budget": tokens, "model_call_budget": calls},
    }


class _FakeModel:
    def __init__(self, patches, reasoning_effort="max", finish_reasons=None, usage_total=20):
        self._patches = patches
        self.reasoning_effort = reasoning_effort
        self._finish_reasons = finish_reasons
        self._usage_total = usage_total
        self.calls: list[dict] = []

    def generate(self, messages, *, seed, max_tokens=None, reasoning_effort=None):
        index = len(self.calls)
        self.calls.append(
            {
                "messages": messages,
                "seed": seed,
                "max_tokens": max_tokens,
                "reasoning_effort": reasoning_effort,
            }
        )
        patch = self._patches[min(index, len(self._patches) - 1)]
        finish = (
            self._finish_reasons[min(index, len(self._finish_reasons) - 1)]
            if self._finish_reasons is not None
            else "stop"
        )
        return ModelReply(
            text=patch,
            usage=ModelUsage(
                prompt_tokens=self._usage_total - 12,
                completion_tokens=12,
                total_tokens=self._usage_total,
            ),
            raw_response={
                "id": f"fake-{index}",
                "choices": [{"message": {"content": patch}, "finish_reason": finish}],
            },
        )


def _patch(value: str) -> str:
    return (
        "diff --git a/src/parser.py b/src/parser.py\n"
        "--- a/src/parser.py\n"
        "+++ b/src/parser.py\n"
        "@@ -1 +1 @@\n"
        f'-VALUE = "old-{value}"\n'
        f'+VALUE = "fixed-{value}"\n'
    )


def test_base_generates_one_prediction_and_records_actual_resources(tmp_path):
    model = _FakeModel([_patch("base")])
    runner = RealFixTaskRunner(model, _common(), tmp_path)

    result = runner.run(
        _task(),
        arm="base",
        repository_context="BASE COMMIT\nSOURCE CONTEXT",
        evaluator=lambda patch: Evaluation(admissible=True, failed_tests=0, error_tests=0),
    )

    assert result.prediction == {
        "instance_id": "owner__project-1",
        "model_name_or_path": "model-x",
        "model_patch": _patch("base"),
    }
    assert len(model.calls) == 1
    assert result.resources["model_calls"] == 1
    assert result.resources["total_tokens"] == 20
    assert result.resources["wall_time_ms"] >= 0
    assert result.resources["cost_usd"] is None
    assert result.status == "model_prediction_generated_not_officially_evaluated"
    assert result.responses_path.is_file()
    assert result.trace_path.is_file()
    response = json.loads(result.responses_path.read_text(encoding="utf-8").strip())
    assert response["response"]["id"] == "fake-0"
    assert "api_key" not in json.dumps(response).lower()


def test_iterative_uses_latest_parent_and_stops_cleanly_at_token_cap(tmp_path):
    model = _FakeModel([_patch("one"), _patch("two"), _patch("three")])
    runner = RealFixTaskRunner(model, _common(calls=3, tokens=20), tmp_path)
    evaluations = iter(
        [
            Evaluation(admissible=True, failed_tests=2, error_tests=0),
            Evaluation(admissible=True, failed_tests=1, error_tests=0),
            Evaluation(admissible=True, failed_tests=0, error_tests=0),
        ]
    )

    result = runner.run(
        _task(),
        arm="iterative",
        repository_context="SOURCE CONTEXT",
        evaluator=lambda patch: next(evaluations),
    )

    assert len(model.calls) == 1
    assert result.resources["total_tokens"] == 20
    assert result.prediction["model_patch"] == _patch("one")
    assert result.resources["budget_exceeded"] is False


def test_non_base_requires_an_explicit_sandbox_evaluator(tmp_path):
    runner = RealFixTaskRunner(_FakeModel([_patch("one")]), _common(), tmp_path)

    with pytest.raises(ValueError, match="sandbox evaluator"):
        runner.run(_task(), arm="greedy", repository_context="SOURCE", evaluator=None)


def test_empty_model_patch_is_preserved_for_official_failure_scoring(tmp_path):
    runner = RealFixTaskRunner(_FakeModel(["I could not produce a patch"]), _common(), tmp_path)

    result = runner.run(
        _task(),
        arm="base",
        repository_context="SOURCE CONTEXT",
        evaluator=lambda patch: Evaluation(admissible=True, failed_tests=0, error_tests=0),
    )

    assert result.prediction["model_patch"] == ""
    assert json.loads(result.prediction_path.read_text(encoding="utf-8"))["model_patch"] == ""


def test_external_sandbox_protocol_and_infrastructure_failure(tmp_path):
    task = _task(split="held_out")
    request_probe = (
        "import json,sys; "
        "request=json.load(sys.stdin); "
        "assert set(request['task']) == {'instance_id','repo','problem_statement','base_commit','split'}; "
        "assert request['allowed_feedback'] == 'existing-base-tests-only'; "
        "print(json.dumps({'admissible': True, 'failed_tests': 2, 'error_tests': 0, "
        "'feedback': 'two existing tests failed', 'protected_paths': []}))"
    )
    evaluator = ExternalSandboxEvaluator(
        [sys.executable, "-c", request_probe], task=task, timeout_seconds=10
    )

    result = evaluator(_patch("candidate"))

    assert result.failed_tests == 2
    assert result.feedback == "two existing tests failed"

    failing = ExternalSandboxEvaluator(
        [sys.executable, "-c", "import sys; sys.exit(7)"],
        task=task,
        timeout_seconds=10,
    )
    with pytest.raises(SandboxInfraError, match="exit 7"):
        failing(_patch("candidate"))


def test_held_out_uses_only_manifest_task_fields_in_prompt(tmp_path):
    model = _FakeModel([_patch("held-out")])
    runner = RealFixTaskRunner(model, _common(), tmp_path)
    task = _task(split="held_out")

    runner.run(
        task,
        arm="base",
        repository_context="ONLY BASE SOURCE; NO GOLD OR TEST PATCH",
        evaluator=lambda patch: Evaluation(admissible=True, failed_tests=0, error_tests=0),
    )

    prompt = json.dumps(model.calls[0]["messages"])
    assert task["problem_statement"] in prompt
    assert "gold patch" not in prompt.lower()
    assert "test patch content" not in prompt.lower()


def test_structured_edits_are_converted_to_an_applicable_diff(tmp_path):
    repository, commit = make_repository(tmp_path)
    response = json.dumps(
        {
            "edits": [
                {
                    "path": "src/parser.py",
                    "old": 'VALUE = "old"',
                    "new": 'VALUE = "new"',
                }
            ]
        }
    )
    model = _FakeModel([response])
    runner = RealFixTaskRunner(model, _common(calls=1), tmp_path / "work")
    task = {**_task(), "base_commit": commit}

    result = runner.run(
        task,
        arm="base",
        repository_context="SOURCE CONTEXT",
        evaluator=lambda patch: Evaluation(admissible=True, failed_tests=0, error_tests=0),
        repository=repository,
    )

    patch = result.prediction["model_patch"]
    assert patch.startswith("diff --git a/src/parser.py b/src/parser.py\n")
    assert 'VALUE = "new"' in patch
    applied = subprocess.run(
        ["git", "-C", str(repository), "apply", "--check", "-"],
        input=patch,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert applied.returncode == 0
    trace = json.loads(result.trace_path.read_text(encoding="utf-8"))
    assert trace["patch_pipeline"]["edit_errors"] == 0


def test_edit_error_is_retried_with_feedback(tmp_path):
    repository, commit = make_repository(tmp_path)
    bad = json.dumps({"edits": [{"path": "src/parser.py", "old": "NOT IN FILE", "new": "x"}]})
    good = json.dumps(
        {"edits": [{"path": "src/parser.py", "old": 'VALUE = "old"', "new": 'VALUE = "new"'}]}
    )
    model = _FakeModel([bad, good])
    runner = RealFixTaskRunner(model, _common(calls=2), tmp_path / "work")
    task = {**_task(), "base_commit": commit}
    evaluated: list[str] = []

    result = runner.run(
        task,
        arm="iterative",
        repository_context="SOURCE CONTEXT",
        evaluator=lambda patch: (
            evaluated.append(patch) or Evaluation(admissible=True, failed_tests=0, error_tests=0)
        ),
        repository=repository,
    )

    assert len(model.calls) == 2
    assert "not found verbatim" in json.dumps(model.calls[1]["messages"])
    assert len(evaluated) == 1
    assert 'VALUE = "new"' in result.prediction["model_patch"]
    trace = json.loads(result.trace_path.read_text(encoding="utf-8"))
    assert trace["patch_pipeline"]["edit_errors"] == 1


def test_step_down_reasoning_ladder():
    assert _step_down_reasoning("max") == "high"
    assert _step_down_reasoning("high") == "low"
    assert _step_down_reasoning("low") == "low"
    assert _step_down_reasoning(None) is None
    assert _step_down_reasoning("bogus") == "bogus"
    assert _finish_reason({"choices": [{"finish_reason": "length"}]}) == "length"
    assert _finish_reason({"choices": [{"finish_reason": "stop"}]}) == "stop"
    assert _finish_reason({"choices": []}) is None
    assert _finish_reason({}) is None
    assert _finish_reason(None) is None


def test_length_finish_steps_down_reasoning_on_retry(tmp_path):
    repository, commit = make_repository(tmp_path)
    model = _FakeModel(["", VALID_PATCH], finish_reasons=["length", "stop"])
    runner = RealFixTaskRunner(model, _common(calls=2), tmp_path / "work")
    task = {**_task(), "base_commit": commit}
    evaluated: list[str] = []

    result = runner.run(
        task,
        arm="base",
        repository_context="SOURCE CONTEXT",
        evaluator=lambda patch: (
            evaluated.append(patch) or Evaluation(admissible=True, failed_tests=0, error_tests=0)
        ),
        repository=repository,
    )

    assert len(model.calls) == 2
    assert model.calls[0]["reasoning_effort"] == "max"
    assert model.calls[1]["reasoning_effort"] == "high"
    assert evaluated == [VALID_PATCH]
    assert result.prediction["model_patch"] == VALID_PATCH
    responses = [
        json.loads(line) for line in result.responses_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [entry["reasoning_effort"] for entry in responses] == ["max", "high"]


def test_minimum_remaining_budget_stops_search(tmp_path):
    repository, commit = make_repository(tmp_path)
    model = _FakeModel([MISSING_PATH_PATCH], usage_total=1000)
    runner = RealFixTaskRunner(model, _common(calls=3, tokens=5000), tmp_path / "work")
    task = {**_task(), "base_commit": commit}

    runner.run(
        task,
        arm="iterative",
        repository_context="SOURCE CONTEXT",
        evaluator=lambda patch: Evaluation(admissible=False, failed_tests=1, error_tests=0),
        repository=repository,
    )

    # One call leaves 4,000 of 5,000 tokens, below the 4,096 floor.
    assert len(model.calls) == 1

    control = _FakeModel([MISSING_PATH_PATCH], usage_total=1000)
    control_runner = RealFixTaskRunner(control, _common(calls=3, tokens=100000), tmp_path / "work2")
    control_runner.run(
        task,
        arm="iterative",
        repository_context="SOURCE CONTEXT",
        evaluator=lambda patch: Evaluation(admissible=False, failed_tests=1, error_tests=0),
        repository=repository,
    )

    assert len(control.calls) == 3
    assert MIN_REMAINING_TOKENS == 4096


def test_gate_rejects_bad_patch_and_retries_with_feedback(tmp_path):
    repository, commit = make_repository(tmp_path)
    model = _FakeModel([MISSING_PATH_PATCH, VALID_PATCH])
    runner = RealFixTaskRunner(model, _common(calls=2), tmp_path / "work")
    task = {**_task(), "base_commit": commit}
    evaluated: list[str] = []

    def sandbox(patch: str) -> Evaluation:
        evaluated.append(patch)
        return Evaluation(admissible=True, failed_tests=0, error_tests=0)

    result = runner.run(
        task,
        arm="iterative",
        repository_context="SOURCE CONTEXT",
        evaluator=sandbox,
        repository=repository,
    )

    assert len(model.calls) == 2
    assert "REJECTED BEFORE SANDBOX" in json.dumps(model.calls[1]["messages"])
    assert evaluated == [VALID_PATCH]
    assert result.prediction["model_patch"] == VALID_PATCH
    trace = json.loads(result.trace_path.read_text(encoding="utf-8"))
    assert trace["patch_pipeline"]["gate_stats"] == {
        "checked": 2,
        "invalid_diff": 0,
        "protected": 0,
        "path_missing": 1,
        "strict_mismatch": 0,
        "passed": 1,
    }


def test_gate_repairs_miscounted_hunk_before_sandbox(tmp_path):
    repository, commit = make_repository(tmp_path)
    miscounted = VALID_PATCH.replace("@@ -1,4 +1,4 @@", "@@ -1 +1 @@")
    model = _FakeModel([miscounted])
    runner = RealFixTaskRunner(model, _common(calls=1), tmp_path / "work")
    task = {**_task(), "base_commit": commit}
    evaluated: list[str] = []

    def sandbox(patch: str) -> Evaluation:
        evaluated.append(patch)
        return Evaluation(admissible=True, failed_tests=0, error_tests=0)

    result = runner.run(
        task,
        arm="base",
        repository_context="SOURCE CONTEXT",
        evaluator=sandbox,
        repository=repository,
    )

    assert evaluated == [VALID_PATCH]
    assert result.prediction["model_patch"] == VALID_PATCH


def test_smoke_failure_is_retried_with_feedback(tmp_path):
    repository, commit = make_repository(tmp_path)
    model = _FakeModel([VALID_PATCH, VALID_PATCH])
    runner = RealFixTaskRunner(model, _common(calls=2), tmp_path / "work")
    task = {**_task(), "base_commit": commit}
    smoke_calls: list[str] = []

    class FakeSmoke:
        def __init__(self):
            self.stats = SmokeStats()

        def __call__(self, patch: str) -> Evaluation:
            smoke_calls.append(patch)
            self.stats.checked += 1
            if len(smoke_calls) == 1:
                self.stats.rejected += 1
                return Evaluation(
                    admissible=False,
                    failed_tests=0,
                    error_tests=1,
                    feedback="SMOKE FAILED: parser breaks import",
                )
            self.stats.passed += 1
            return Evaluation(admissible=True, failed_tests=0, error_tests=0)

    evaluated: list[str] = []

    def sandbox(patch: str) -> Evaluation:
        evaluated.append(patch)
        return Evaluation(admissible=True, failed_tests=0, error_tests=0)

    result = runner.run(
        task,
        arm="base",
        repository_context="SOURCE CONTEXT",
        evaluator=sandbox,
        repository=repository,
        smoke_evaluator=FakeSmoke(),
    )

    assert len(model.calls) == 2
    assert "SMOKE FAILED" in json.dumps(model.calls[1]["messages"])
    assert smoke_calls == [VALID_PATCH, VALID_PATCH]
    assert evaluated == [VALID_PATCH]
    assert result.prediction["model_patch"] == VALID_PATCH
    trace = json.loads(result.trace_path.read_text(encoding="utf-8"))
    assert trace["patch_pipeline"]["smoke_check"] == SMOKE_VERSION
    assert trace["patch_pipeline"]["smoke_stats"] == {
        "checked": 2,
        "passed": 1,
        "rejected": 1,
        "inconclusive": 0,
        "import_checked": 0,
        "import_passed": 0,
        "import_rejected": 0,
        "import_inconclusive": 0,
        "test_checked": 0,
        "test_passed": 0,
        "test_rejected": 0,
        "test_inconclusive": 0,
        "total_seconds": 0.0,
        "import_seconds": 0.0,
        "test_seconds": 0.0,
    }


def test_no_smoke_evaluator_is_recorded_as_not_configured(tmp_path):
    model = _FakeModel([_patch("base")])
    runner = RealFixTaskRunner(model, _common(), tmp_path)

    result = runner.run(
        _task(),
        arm="base",
        repository_context="SOURCE CONTEXT",
        evaluator=lambda patch: Evaluation(admissible=True, failed_tests=0, error_tests=0),
    )

    trace = json.loads(result.trace_path.read_text(encoding="utf-8"))
    assert trace["patch_pipeline"]["smoke_check"] == "not_configured"
    assert trace["patch_pipeline"]["smoke_stats"] == {
        "checked": 0,
        "passed": 0,
        "rejected": 0,
        "inconclusive": 0,
        "import_checked": 0,
        "import_passed": 0,
        "import_rejected": 0,
        "import_inconclusive": 0,
        "test_checked": 0,
        "test_passed": 0,
        "test_rejected": 0,
        "test_inconclusive": 0,
        "total_seconds": 0.0,
        "import_seconds": 0.0,
        "test_seconds": 0.0,
    }
