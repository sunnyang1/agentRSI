"""Offline tests for held-out existing-base-tests-only sandbox feedback."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from experiments.realfix_heldout_sandbox import HeldoutSandboxError, evaluate_request


def _task() -> dict[str, str]:
    return {
        "instance_id": "owner__project-1",
        "repo": "owner/project",
        "problem_statement": "Fix parser. Existing tests: tests/test_parser.py",
        "base_commit": "a" * 40,
        "split": "held_out",
    }


def _request(patch: str) -> dict:
    return {
        "task": _task(),
        "patch": patch,
        "allowed_feedback": "existing-base-tests-only",
    }


def _patch(path: str = "src/parser.py") -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"


def _dataset(tmp_path: Path, **extra: str) -> Path:
    record = {
        "instance_id": "owner__project-1",
        "repo": "owner/project",
        "problem_statement": "Existing tests: tests/test_parser.py",
        "base_commit": "a" * 40,
        "image": "example/image:latest",
        **extra,
    }
    path = tmp_path / "dataset.jsonl"
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    return path


def test_heldout_existing_test_feedback_uses_isolated_docker(tmp_path):
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            command, 1, "FAILED tests/test_parser.py::x\nERROR tests/test_b.py::y\n", ""
        )

    result = evaluate_request(
        _request(_patch()),
        dataset=_dataset(tmp_path, patch="gold patch", test_patch="hidden tests"),
        work_root=tmp_path / "sandbox",
        runner=fake_run,
    )

    command = captured["command"]
    assert isinstance(command, list)
    assert "--network" in command and "none" in command
    assert "example/image:latest" in command
    assert "tests/test_parser.py" in json.dumps(command)
    assert "hidden tests" not in result["feedback"]
    assert "gold patch" not in result["feedback"]
    assert result["admissible"] is True
    assert result["failed_tests"] == 1
    assert result["error_tests"] == 1


def test_heldout_fallback_compiles_only_changed_python_files(tmp_path):
    request = _request(_patch())
    request["task"]["problem_statement"] = "Fix parser."
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        return subprocess.CompletedProcess(command, 0, "", "")

    result = evaluate_request(
        request,
        dataset=_dataset(tmp_path),
        work_root=tmp_path / "sandbox",
        runner=fake_run,
    )

    command_text = json.dumps(captured["command"])
    assert "python -m compileall -q" in command_text
    assert "src/parser.py" in command_text
    assert '"."' not in command_text
    assert result["admissible"] is True


def test_heldout_reuses_legacy_crlf_candidate_artifact(tmp_path):
    request = _request(_patch())
    digest = hashlib.sha256(
        (request["task"]["instance_id"] + "\0" + request["patch"]).encode("utf-8")
    ).hexdigest()
    work_dir = tmp_path / "sandbox" / request["task"]["instance_id"] / digest[:24]
    work_dir.mkdir(parents=True)
    (work_dir / "patch.diff").write_bytes(request["patch"].replace("\n", "\r\n").encode())

    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, "", "")

    result = evaluate_request(
        request,
        dataset=_dataset(tmp_path),
        work_root=tmp_path / "sandbox",
        runner=fake_run,
    )

    assert result["admissible"] is True


def test_heldout_rejects_dev_feedback_scope(tmp_path):
    request = _request(_patch())
    request["allowed_feedback"] = "dev-container-feedback"
    with pytest.raises(HeldoutSandboxError, match="existing-base-tests-only"):
        evaluate_request(
            request,
            dataset=_dataset(tmp_path),
            work_root=tmp_path / "sandbox",
            runner=lambda *args, **kwargs: None,
        )


def test_heldout_protected_test_edit_never_starts_docker(tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError("docker must not start")

    result = evaluate_request(
        _request(_patch("tests/test_parser.py")),
        dataset=_dataset(tmp_path),
        work_root=tmp_path / "sandbox",
        runner=forbidden,
    )

    assert result["admissible"] is False
    assert result["protected_paths"] == ["tests/test_parser.py"]


def test_heldout_malformed_diff_is_model_failure(tmp_path):
    malformed = _patch().replace("@@ -1 +1 @@", "@@ -1,2 +1,2 @@")
    result = evaluate_request(
        _request(malformed),
        dataset=_dataset(tmp_path),
        work_root=tmp_path / "sandbox",
        runner=lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("docker must not start")
        ),
    )
    assert result["admissible"] is False
    assert result["error_tests"] == 1


def test_heldout_patch_apply_failure_is_inadmissible(tmp_path):
    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 91, "", "patch failed")

    result = evaluate_request(
        _request(_patch()),
        dataset=_dataset(tmp_path),
        work_root=tmp_path / "sandbox",
        runner=fake_run,
    )
    assert result == {
        "admissible": False,
        "failed_tests": 0,
        "error_tests": 1,
        "feedback": "Candidate patch failed git apply in the held-out base image.",
        "protected_paths": [],
    }


def test_heldout_missing_image_is_infrastructure_error(tmp_path):
    dataset = _dataset(tmp_path)
    payload = [json.loads(dataset.read_text(encoding="utf-8"))]
    del payload[0]["image"]
    dataset.write_text(json.dumps(payload[0]) + "\n", encoding="utf-8")
    with pytest.raises(HeldoutSandboxError, match="image"):
        evaluate_request(
            _request(_patch()),
            dataset=dataset,
            work_root=tmp_path / "sandbox",
            runner=lambda *args, **kwargs: None,
        )
