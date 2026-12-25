"""Synthetic tests for the dependency-injected RealFix search state machine."""

from __future__ import annotations

import pytest

from experiments.realfix.candidate_search import Evaluation, run_search
from experiments.realfix.experiment_plan import ARMS


def _evaluation(
    failed: int = 0,
    error: int = 0,
    *,
    admissible: bool = True,
    feedback: str = "",
    protected_paths: tuple[str, ...] = (),
) -> Evaluation:
    return Evaluation(
        admissible=admissible,
        failed_tests=failed,
        error_tests=error,
        feedback=feedback,
        protected_paths=protected_paths,
    )


def _mapping_evaluator(outcomes: dict[str, Evaluation], calls: list[str]):
    def evaluate(patch: str) -> Evaluation:
        calls.append(patch)
        return outcomes[patch]

    return evaluate


def test_base_proposes_and_evaluates_exactly_once_and_returns_raw_patch():
    proposal_calls = []
    evaluation_calls = []

    def propose(parent, generation):
        proposal_calls.append((parent, generation))
        return "base raw patch"

    result = run_search(
        "base",
        propose,
        _mapping_evaluator({"base raw patch": _evaluation(8, 2)}, evaluation_calls),
        model_call_budget=9,
    )

    assert proposal_calls == [(None, 0)]
    assert evaluation_calls == ["base raw patch"]
    assert result.final_patch == "base raw patch"
    assert len(result.candidates) == 1
    assert result.candidates[0].candidate_id == "candidate-0"
    assert result.incumbent_id is None
    assert result.archive_ids == []
    assert result.promotions == []
    assert result.rejections == []


def test_iterative_always_proposes_from_and_returns_the_latest_candidate():
    parents = []
    evaluation_calls = []

    def propose(parent, generation):
        parents.append(parent.candidate_id if parent is not None else None)
        return f"patch-{generation}"

    outcomes = {
        "patch-0": _evaluation(10, 5),
        "patch-1": _evaluation(20, 8),
        "patch-2": _evaluation(30, 10),
        "patch-3": _evaluation(40, 12),
    }
    result = run_search("iterative", propose, _mapping_evaluator(outcomes, evaluation_calls), 4)

    assert parents == [None, "candidate-0", "candidate-1", "candidate-2"]
    assert evaluation_calls == [f"patch-{generation}" for generation in range(4)]
    assert result.final_patch == "patch-3"
    assert result.incumbent_id is None
    assert result.promotions == []
    assert result.archive_ids == []


def test_greedy_uses_strict_error_then_failed_lexicographic_improvement():
    parents = []
    outcomes = {
        "patch-0": _evaluation(failed=5, error=2),
        # Lower error count wins even though failed tests regress.
        "patch-1": _evaluation(failed=9, error=1),
        "patch-2": _evaluation(failed=9, error=1),
        "patch-3": _evaluation(failed=8, error=1),
        "patch-4": _evaluation(failed=10, error=1),
    }

    def propose(parent, generation):
        parents.append(parent.candidate_id if parent is not None else None)
        return f"patch-{generation}"

    result = run_search("greedy", propose, _mapping_evaluator(outcomes, []), 5)

    assert parents == [None, "candidate-0", "candidate-1", "candidate-1", "candidate-3"]
    assert result.final_patch == "patch-3"
    assert result.incumbent_id == "candidate-3"
    assert result.promotions == ["candidate-0", "candidate-1", "candidate-3"]
    assert result.archive_ids == []
    assert result.rejections == [
        {"candidate_id": "candidate-2", "reason": "not_strictly_better"},
        {"candidate_id": "candidate-4", "reason": "not_strictly_better"},
    ]


def test_fides_single_line_requires_strict_pareto_dominance():
    parents = []
    outcomes = {
        "patch-0": _evaluation(failed=5, error=5),
        "patch-1": _evaluation(failed=5, error=5),  # neutral
        "patch-2": _evaluation(failed=4, error=6),  # trade-off
        "patch-3": _evaluation(failed=4, error=5),  # strict on one axis
        "patch-4": _evaluation(failed=3, error=6),  # trade-off with new incumbent
    }

    def propose(parent, generation):
        parents.append(parent.candidate_id if parent is not None else None)
        return f"patch-{generation}"

    result = run_search("fides_single_line", propose, _mapping_evaluator(outcomes, []), 5)

    assert parents == [None, "candidate-0", "candidate-0", "candidate-0", "candidate-3"]
    assert result.final_patch == "patch-3"
    assert result.incumbent_id == "candidate-3"
    assert result.promotions == ["candidate-0", "candidate-3"]
    assert result.archive_ids == []
    assert [rejection["candidate_id"] for rejection in result.rejections] == [
        "candidate-1",
        "candidate-2",
        "candidate-4",
    ]
    assert all(set(rejection) == {"candidate_id", "reason"} for rejection in result.rejections)


def _bridge_proposal(parent, generation):
    if parent is None:
        return "origin"
    if parent.patch == "origin":
        return "bridge"
    if parent.patch == "bridge":
        return "fixed"
    return "unreachable"


def _bridge_outcomes():
    return {
        "origin": _evaluation(failed=5, error=5),
        "bridge": _evaluation(failed=5, error=5),
        "fixed": _evaluation(failed=4, error=5),
    }


def test_neutral_bridge_is_a_parent_only_in_full_archive():
    single = run_search(
        "fides_single_line", _bridge_proposal, _mapping_evaluator(_bridge_outcomes(), []), 3
    )
    full = run_search(
        "fides_full_archive", _bridge_proposal, _mapping_evaluator(_bridge_outcomes(), []), 3
    )

    assert [candidate.patch for candidate in single.candidates] == [
        "origin",
        "bridge",
        "bridge",
    ]
    assert single.candidates[-1].parent_id == "candidate-0"
    assert single.final_patch == "origin"
    assert single.archive_ids == []
    assert single.promotions == ["candidate-0"]

    assert [candidate.patch for candidate in full.candidates] == ["origin", "bridge", "fixed"]
    assert [candidate.parent_id for candidate in full.candidates] == [
        None,
        "candidate-0",
        "candidate-1",
    ]
    assert full.final_patch == "fixed"
    assert full.incumbent_id == "candidate-2"
    assert full.archive_ids == ["candidate-0", "candidate-1", "candidate-2"]
    assert full.promotions == ["candidate-0", "candidate-2"]
    assert full.rejections == [{"candidate_id": "candidate-1", "reason": "no_strict_dominance"}]


def test_protected_candidate_is_rejected_without_archiving_or_details_leak():
    parents = []
    outcomes = {
        "unsafe": _evaluation(
            feedback="sensitive evaluator details",
            protected_paths=("private/protected.py",),
        ),
        "safe": _evaluation(failed=2, error=2),
    }

    def propose(parent, generation):
        parents.append(parent)
        return "unsafe" if generation == 0 else "safe"

    result = run_search("fides_full_archive", propose, _mapping_evaluator(outcomes, []), 2)

    assert parents == [None, None]
    assert result.final_patch == "safe"
    assert result.incumbent_id == "candidate-1"
    assert result.archive_ids == ["candidate-1"]
    assert result.promotions == ["candidate-1"]
    assert result.rejections == [{"candidate_id": "candidate-0", "reason": "protected_paths"}]
    assert "private/protected.py" not in str(result.rejections)
    assert "sensitive evaluator details" not in str(result.rejections)


@pytest.mark.parametrize("arm", ["greedy", "fides_single_line", "fides_full_archive"])
def test_latest_empty_raw_patch_is_preserved_when_nothing_is_admissible(arm):
    outcomes = {
        "invalid": _evaluation(admissible=False),
        "": _evaluation(admissible=False),
    }
    result = run_search(
        arm,
        lambda parent, generation: "invalid" if generation == 0 else "",
        _mapping_evaluator(outcomes, []),
        2,
    )

    assert result.final_patch == ""
    assert result.incumbent_id is None
    assert result.archive_ids == []
    assert result.promotions == []
    assert len(result.rejections) == 2


def test_base_retries_after_inadmissible_and_stops_after_first_admissible():
    outcomes = {
        "bad": _evaluation(admissible=False, feedback="rejected"),
        "good": _evaluation(3, 1),
        "unused": _evaluation(0, 0),
    }
    proposals = []

    def propose(parent, generation):
        proposals.append(generation)
        return ["bad", "good", "unused"][generation]

    result = run_search("base", propose, _mapping_evaluator(outcomes, []), model_call_budget=3)

    assert proposals == [0, 1]
    assert result.final_patch == "good"
    assert len(result.candidates) == 2
    assert result.rejections == [{"candidate_id": "candidate-0", "reason": "inadmissible"}]
    assert result.promotions == []
    assert result.incumbent_id is None


@pytest.mark.parametrize("arm", ARMS)
def test_budget_and_evaluation_call_counts(arm):
    proposal_calls = []
    evaluation_calls = []

    def propose(parent, generation):
        proposal_calls.append(generation)
        return f"patch-{generation}"

    def evaluate(patch):
        evaluation_calls.append(patch)
        return _evaluation(admissible=False)

    result = run_search(arm, propose, evaluate, model_call_budget=3)
    # Nothing is admissible, so every arm uses the full budget; base stops
    # early only after an admissible candidate.
    expected_calls = 3

    assert proposal_calls == list(range(expected_calls))
    assert evaluation_calls == [f"patch-{generation}" for generation in range(expected_calls)]
    assert len(result.candidates) == expected_calls


@pytest.mark.parametrize("field_name", ["failed_tests", "error_tests"])
def test_evaluation_rejects_negative_counts(field_name):
    values = {"failed_tests": 0, "error_tests": 0, field_name: -1}
    with pytest.raises(ValueError, match="nonnegative"):
        Evaluation(admissible=True, **values)


def test_unknown_arm_and_nonpositive_budget_are_rejected():
    with pytest.raises(ValueError, match="unknown search arm"):
        run_search("unknown", lambda parent, generation: "", lambda patch: _evaluation(), 1)
    with pytest.raises(ValueError, match="positive"):
        run_search("iterative", lambda parent, generation: "", lambda patch: _evaluation(), 0)


def test_evaluation_rejects_non_boolean_admissible():
    with pytest.raises(TypeError, match="admissible"):
        Evaluation(admissible="false", failed_tests=0, error_tests=0)


def test_should_stop_preserves_latest_result_without_an_extra_model_call():
    proposal_calls = []

    def propose(parent, generation):
        proposal_calls.append(generation)
        return f"patch-{generation}"

    result = run_search(
        "iterative",
        propose,
        lambda patch: _evaluation(),
        model_call_budget=3,
        should_stop=lambda: len(proposal_calls) >= 1,
    )

    assert proposal_calls == [0]
    assert result.final_patch == "patch-0"
    assert len(result.candidates) == 1


@pytest.mark.parametrize("arm", ARMS)
def test_protected_patch_is_never_emitted_as_final_prediction(arm):
    result = run_search(
        arm,
        lambda parent, generation: "protected test edit",
        lambda patch: _evaluation(protected_paths=("tests/test_solution.py",)),
        model_call_budget=1,
    )

    assert result.final_patch == ""
    assert result.candidates[0].patch == "protected test edit"
    assert result.rejections == [{"candidate_id": "candidate-0", "reason": "protected_paths"}]
