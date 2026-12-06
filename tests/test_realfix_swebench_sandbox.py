"""Offline tests for the official SWE-bench development sandbox adapter."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from experiments.realfix_swebench_sandbox import (
    OfficialSandboxError,
    _force_lf_script_writes,
    evaluate_request,
)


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


def test_force_lf_script_writes_only_patches_sh_and_diff(tmp_path):
    # On Windows default text mode turns every \n into \r\n; the override must
    # neutralize that for eval.sh/patch.diff but leave other artifacts to the
    # host default. Verify byte-level and that the method is restored on exit.
    original = Path.write_text
    with _force_lf_script_writes():
        assert Path.write_text is not original
        (tmp_path / "eval.sh").write_text("set -e\ncd /testbed\n", encoding="utf-8")
        (tmp_path / "patch.diff").write_text("--- a\n+++ b\n", encoding="utf-8")
        (tmp_path / "results.json").write_text('{"a":1}\n', encoding="utf-8")

    assert Path.write_text is original
    # Scripts and patches are always LF regardless of host.
    assert b"\r" not in (tmp_path / "eval.sh").read_bytes()
    assert b"\r" not in (tmp_path / "patch.diff").read_bytes()
    # JSON keeps host default (LF on POSIX, CRLF on Windows); both parse fine.
    json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))


def test_force_lf_script_writes_restores_on_exception(tmp_path):
    original = Path.write_text
    with pytest.raises(RuntimeError):
        with _force_lf_script_writes():
            raise RuntimeError("harness exploded")
    assert Path.write_text is original


def test_evaluate_request_wraps_runner_with_lf_override(tmp_path):
    captured: list[tuple[str, bytes]] = []

    def runner(**kwargs):
        work = Path(kwargs["predictions_path"]).parent
        log_dir = work / "logs" / "evaluation" / kwargs["run_id"]
        model = json.loads(Path(kwargs["predictions_path"]).read_text(encoding="utf-8"))
        instance_dir = log_dir / model["model_name_or_path"] / "sympy__sympy-13798"
        instance_dir.mkdir(parents=True)
        # Emulate harness writing eval.sh/patch.diff via Path.write_text.
        script = log_dir / "eval.sh"
        script.write_text("#!/bin/bash\nset -uxo pipefail\n", encoding="utf-8")
        patch = instance_dir / "patch.diff"
        patch.write_text("--- a\n+++ b\n", encoding="utf-8")
        captured.append(("sh", script.read_bytes()))
        captured.append(("diff", patch.read_bytes()))
        results = {
            "schema_version": 2,
            "resolved_instances": 0,
            "unresolved_instances": 1,
            "error_instances": 0,
            "empty_patch_instances": 0,
            "infra_failure_instances": 0,
            "ambiguous_failure_instances": 0,
        }
        (log_dir / "results.json").write_text(json.dumps(results), encoding="utf-8")
        (instance_dir / "report.json").write_text(
            json.dumps(
                {
                    "sympy__sympy-13798": {
                        "patch_successfully_applied": True,
                        "resolved": False,
                        "tests_status": {
                            "FAIL_TO_PASS": {"failure": ["required"], "success": []},
                            "PASS_TO_PASS": {"failure": [], "success": ["existing"]},
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

    evaluate_request(
        _request(_source_patch()),
        dataset=tmp_path / "dataset.jsonl",
        model_name="model-x",
        work_root=tmp_path / "sandbox",
        runner=runner,
    )

    assert captured and all(b"\r" not in data for _, data in captured)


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
