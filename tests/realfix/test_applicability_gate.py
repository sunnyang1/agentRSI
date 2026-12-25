"""Tests for the pre-sandbox applicability gate."""

from __future__ import annotations

import pytest

from experiments.realfix.applicability_gate import PatchApplicabilityGate, PatchGateError
from experiments.realfix.patch_policy import normalize_patch
from tests.realfix.support import (
    MISSING_PATH_PATCH,
    PROTECTED_PATCH,
    VALID_PATCH,
    WRONG_CONTEXT_PATCH,
    make_repository,
)


def _gate(tmp_path, *, strict: bool = False):
    repository, commit = make_repository(tmp_path)
    return (
        PatchApplicabilityGate(repository, commit, tmp_path / "gate", strict=strict),
        commit,
    )


def test_valid_patch_is_allowed_through(tmp_path):
    gate, _ = _gate(tmp_path)

    assert gate.evaluate(normalize_patch(VALID_PATCH)) is None
    assert gate.stats.passed == 1
    assert gate.stats.checked == 1


def test_context_mismatch_passes_through_unless_strict(tmp_path):
    gate, _ = _gate(tmp_path)

    assert gate.evaluate(WRONG_CONTEXT_PATCH) is None
    assert gate.stats.strict_mismatch == 0
    assert gate.stats.passed == 1


def test_strict_gate_rejects_context_mismatch_before_the_sandbox(tmp_path):
    gate, commit = _gate(tmp_path, strict=True)

    result = gate.evaluate(WRONG_CONTEXT_PATCH)

    assert result is not None
    assert result.admissible is False
    assert result.error_tests == 1
    assert result.failed_tests == 0
    assert "does not apply" in result.feedback
    assert commit in result.feedback
    assert gate.stats.strict_mismatch == 1


def test_missing_path_is_rejected_with_a_path_hint_and_git_error(tmp_path):
    gate, _ = _gate(tmp_path)

    result = gate.evaluate(MISSING_PATH_PATCH)

    assert result is not None
    assert result.admissible is False
    assert "src/missing.py" in result.feedback
    assert "SOURCE CONTEXT" in result.feedback
    assert gate.stats.path_missing == 1


def test_protected_test_edit_is_rejected_without_applying(tmp_path):
    gate, _ = _gate(tmp_path)

    result = gate.evaluate(PROTECTED_PATCH)

    assert result is not None
    assert result.admissible is False
    assert result.protected_paths == ("tests/test_parser.py",)
    assert "protected" in result.feedback
    assert gate.stats.protected == 1


def test_malformed_patch_is_a_model_failure_not_infrastructure(tmp_path):
    gate, _ = _gate(tmp_path)

    result = gate.evaluate("diff --git a/x b/x\n@@ broken @@\n")

    assert result is not None
    assert result.error_tests == 1
    assert "not a valid unified diff" in result.feedback
    assert gate.stats.invalid_diff == 1


def test_empty_output_is_left_to_the_sandbox(tmp_path):
    gate, _ = _gate(tmp_path)

    assert gate.evaluate("") is None
    assert gate.stats.passed == 1


def test_missing_base_commit_is_an_infrastructure_error(tmp_path):
    repository, _ = make_repository(tmp_path)
    gate = PatchApplicabilityGate(repository, "0" * 40, tmp_path / "gate")

    with pytest.raises(PatchGateError):
        gate.evaluate(VALID_PATCH)
