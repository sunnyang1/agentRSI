"""Offline tests for the official SWE-bench development sandbox adapter."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from experiments.realfix_swebench_sandbox import OfficialSandboxError, evaluate_request


def _task(split: str = "dev") -> dict[str, str]:
    return {
        "instance_id": "sympy__sympy-13798",
        "repo": "sympy/sympy",
        "problem_statement": "Fix latex without modifying tests.",
        "base_commit": "a" * 40,
        "split": split,
    }


def _request(patch: str, split: str = "dev") -> dict:
    return {
        "task": _task(split),
        "patch": patch,
        "allowed_feedback": "dev-container-feedback"
        if split == "dev"
        else "existing-base-tests-only",
    }


def _source_patch(path: str = "sympy/printing/latex.py") -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"


def _fake_official_runner(work_dir: Path | None = None, *, resolved: bool = False):
    def run(**kwargs):
        run_id = kwargs["run_id"]
        model = kwargs["predictions_path"]
        prediction = json.loads(Path(model).read_text(encoding="utf-8"))
        log_dir = Path(model).parent / "logs" / "evaluation" / run_id
        instance_dir = log_dir / prediction["model_name_or_path"] / "sympy__sympy-13798"
        instance_dir.mkdir(parents=True)
        results = {
            "schema_version": 2,
            "resolved_instances": int(resolved),
            "unresolved_instances": int(not resolved),
            "error_instances": 0,
            "empty_patch_instances": 0,
            "infra_failure_instances": 0,
            "ambiguous_failure_instances": 0,
        }
        (log_dir / "results.json").write_text(json.dumps(results), encoding="utf-8")
        report = {
            "sympy__sympy-13798": {
                "patch_successfully_applied": True,
                "infra_failure": False,
                "resolved": resolved,
                "tests_status": {
                    "FAIL_TO_PASS": {
                        "success": ["required"] if resolved else [],
                        "failure": [] if resolved else ["required"],
                    },
                    "PASS_TO_PASS": {"success": ["existing"], "failure": ["regression"]},
                },
            }
        }
        (instance_dir / "report.json").write_text(json.dumps(report), encoding="utf-8")
        (instance_dir / "test_output.txt").write_text("official test feedback", encoding="utf-8")

    return run


def test_dev_official_evaluation_returns_normalized_feedback(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    request = _request(_source_patch())

    result = evaluate_request(
        request,
        dataset=Path("dataset.jsonl"),
        model_name="model-x",
        work_root=Path("sandbox"),
        runner=_fake_official_runner(),
    )

    assert result["admissible"] is True
    assert result["failed_tests"] == 2
    assert result["error_tests"] == 0
    assert "required" in result["feedback"]
    assert "official test feedback" in result["feedback"]
    assert result["protected_paths"] == []


def test_unapplied_patch_without_tests_status_is_a_model_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def runner(**kwargs):
        run_id = kwargs["run_id"]
        model = kwargs["predictions_path"]
        prediction = json.loads(Path(model).read_text(encoding="utf-8"))
        log_dir = Path(model).parent / "logs" / "evaluation" / run_id
        instance_dir = log_dir / prediction["model_name_or_path"] / "sympy__sympy-13798"
        instance_dir.mkdir(parents=True)
        (log_dir / "results.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "resolved_instances": 0,
                    "unresolved_instances": 0,
                    "error_instances": 0,
                    "empty_patch_instances": 0,
                    "infra_failure_instances": 0,
                    "ambiguous_failure_instances": 0,
                }
            ),
            encoding="utf-8",
        )
        (instance_dir / "report.json").write_text(
            json.dumps(
                {
                    "sympy__sympy-13798": {
                        "patch_successfully_applied": False,
                        "infra_failure": False,
                        "resolved": False,
                    }
                }
            ),
            encoding="utf-8",
        )

    result = evaluate_request(
        _request(_source_patch()),
        dataset=Path("dataset.jsonl"),
        model_name="model-x",
        work_root=Path("sandbox"),
        runner=runner,
    )

    assert result["admissible"] is False
    assert result["error_tests"] == 1
    assert "could not apply" in result["feedback"]


def test_protected_test_edit_never_starts_official_evaluation(tmp_path):
    def forbidden(**kwargs):
        raise AssertionError("official evaluation must not start")

    result = evaluate_request(
        _request(_source_patch("sympy/printing/tests/test_latex.py")),
        dataset=tmp_path / "dataset.jsonl",
        model_name="model-x",
        work_root=tmp_path / "sandbox",
        runner=forbidden,
    )

    assert result["admissible"] is False
    assert result["protected_paths"] == ["sympy/printing/tests/test_latex.py"]


def test_empty_patch_is_not_sent_to_docker(tmp_path):
    def forbidden(**kwargs):
        raise AssertionError("official evaluation must not start")

    result = evaluate_request(
        _request(""),
        dataset=tmp_path / "dataset.jsonl",
        model_name="model-x",
        work_root=tmp_path / "sandbox",
        runner=forbidden,
    )

    assert result == {
        "admissible": True,
        "failed_tests": 1,
        "error_tests": 0,
        "feedback": "Empty patch; official container execution skipped.",
        "protected_paths": [],
    }


def test_malformed_diff_is_a_model_failure_not_infrastructure_error(tmp_path):
    malformed = _source_patch().replace("@@ -1 +1 @@", "@@ -1,2 +1,2 @@")

    def forbidden(**kwargs):
        raise AssertionError("official evaluation must not start")

    result = evaluate_request(
        _request(malformed),
        dataset=tmp_path / "dataset.jsonl",
        model_name="model-x",
        work_root=tmp_path / "sandbox",
        runner=forbidden,
    )

    assert result["admissible"] is False
    assert result["error_tests"] == 1
    assert "Invalid unified diff" in result["feedback"]
    assert result["protected_paths"] == []


def test_held_out_official_test_feedback_is_rejected(tmp_path):
    with pytest.raises(OfficialSandboxError, match="held-out"):
        evaluate_request(
            _request(_source_patch(), split="held_out"),
            dataset=tmp_path / "dataset.jsonl",
            model_name="model-x",
            work_root=tmp_path / "sandbox",
            runner=lambda **kwargs: None,
        )


def test_solution_fields_are_rejected_before_evaluation(tmp_path):
    request = _request(_source_patch())
    request["task"]["patch"] = "gold answer"
    with pytest.raises(OfficialSandboxError, match="manifest fields"):
        evaluate_request(
            request,
            dataset=tmp_path / "dataset.jsonl",
            model_name="model-x",
            work_root=tmp_path / "sandbox",
            runner=lambda **kwargs: None,
        )
