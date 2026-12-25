"""Deterministic, dependency-injected search policies for RealFix patches.

The state machine owns proposal lineage, incumbent selection, and exploration
archives only. Model calls and patch evaluation are supplied by callables; no
repository, sandbox, or official evaluation infrastructure is accessed here.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from adl_lite.evolution.code_engine import pareto_dominates
from experiments.realfix.experiment_plan import ARMS


@dataclass(frozen=True)
class Evaluation:
    """Evaluator-owned outcome for one candidate patch."""

    admissible: bool
    failed_tests: int
    error_tests: int
    feedback: str = ""
    protected_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.admissible, bool):
            raise TypeError("admissible must be a boolean")
        for field_name in ("failed_tests", "error_tests"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{field_name} must be an integer")
            if value < 0:
                raise ValueError(f"{field_name} must be nonnegative")


@dataclass(frozen=True)
class Candidate:
    """One evaluated proposal and its position in the search lineage."""

    candidate_id: str
    patch: str
    parent_id: str | None
    generation: int
    evaluation: Evaluation


@dataclass
class SearchResult:
    """Complete candidate history plus the arm-specific selection outcome."""

    arm: str
    final_patch: str
    candidates: list[Candidate]
    incumbent_id: str | None
    archive_ids: list[str]
    promotions: list[str]
    rejections: list[dict]


Proposer = Callable[[Candidate | None, int], str]
Evaluator = Callable[[str], Evaluation]


def _reject(rejections: list[dict], candidate: Candidate, reason: str) -> None:
    """Record only the public rejection schema, never evaluator diagnostics."""
    rejections.append({"candidate_id": candidate.candidate_id, "reason": reason})


def _is_admissible(candidate: Candidate) -> bool:
    return candidate.evaluation.admissible and not candidate.evaluation.protected_paths


def _dominates(candidate: Candidate, incumbent: Candidate) -> bool:
    candidate_evaluation = candidate.evaluation
    incumbent_evaluation = incumbent.evaluation
    return pareto_dominates(
        candidate_evaluation.failed_tests,
        candidate_evaluation.error_tests,
        incumbent_evaluation.failed_tests,
        incumbent_evaluation.error_tests,
    )


def run_search(
    arm: str,
    proposer: Proposer,
    evaluator: Evaluator,
    model_call_budget: int,
    *,
    should_stop: Callable[[], bool] | None = None,
) -> SearchResult:
    """Run one search arm with deterministic lineage and selection semantics.

    Generations and candidate numeric suffixes start at zero. ``base``
    performs up to ``model_call_budget`` proposal/evaluation pairs but stops
    after the first admissible candidate, so it still costs exactly one
    model call when the first candidate is admissible; retries happen only
    on pre-execution rejections (syntax gate, applicability gate, smoke
    check) and base never receives test feedback. Every other arm performs
    at most ``model_call_budget`` pairs, and every proposed candidate is
    evaluated exactly once. ``should_stop`` can stop before the next model
    call while preserving the best already evaluated result.

    ``base`` and ``iterative`` return the latest raw patch without promotion.
    The other arms return their admissible incumbent, or the latest raw patch
    when no admissible incumbent exists. In particular, an empty raw patch is
    preserved for official failure scoring rather than replaced with a
    fabricated non-empty fallback. A selected candidate with protected paths
    remains in the audit history but is emitted only as an empty failed patch.
    """
    if arm not in ARMS:
        raise ValueError(f"unknown search arm {arm!r}")
    if isinstance(model_call_budget, bool) or not isinstance(model_call_budget, int):
        raise TypeError("model_call_budget must be an integer")
    if model_call_budget < 1:
        raise ValueError("model_call_budget must be positive")

    candidates: list[Candidate] = []
    promotions: list[str] = []
    rejections: list[dict] = []
    archive: list[Candidate] = []
    incumbent: Candidate | None = None
    latest: Candidate | None = None
    archive_cursor = 0
    generation_count = model_call_budget

    for generation in range(generation_count):
        if should_stop is not None and should_stop():
            break
        parent: Candidate | None
        if arm in ("base", "greedy", "fides_single_line"):
            parent = incumbent
        elif arm == "iterative":
            parent = latest
        else:
            # Advance only after an actual archive parent is used. Thus the
            # first candidate has no parent, the second uses archive[0], and
            # a newly archived neutral bridge is available to the next round.
            parent = archive[archive_cursor % len(archive)] if archive else None
            if parent is not None:
                archive_cursor += 1

        patch = proposer(parent, generation)
        if not isinstance(patch, str):
            raise TypeError("proposer must return a string patch")
        evaluation = evaluator(patch)
        if not isinstance(evaluation, Evaluation):
            raise TypeError("evaluator must return an Evaluation")
        candidate = Candidate(
            candidate_id=f"candidate-{generation}",
            patch=patch,
            parent_id=parent.candidate_id if parent is not None else None,
            generation=generation,
            evaluation=evaluation,
        )
        candidates.append(candidate)
        latest = candidate

        if not _is_admissible(candidate):
            reason = "protected_paths" if evaluation.protected_paths else "inadmissible"
            _reject(rejections, candidate, reason)
            continue

        if arm == "base":
            # Base retries only on pre-execution rejections: stop at the first
            # admissible candidate, so a single generation still costs one
            # model call when the first candidate is admissible.
            break

        if arm == "iterative":
            continue

        if arm == "greedy":
            candidate_metrics = (evaluation.error_tests, evaluation.failed_tests)
            incumbent_metrics = (
                (incumbent.evaluation.error_tests, incumbent.evaluation.failed_tests)
                if incumbent is not None
                else None
            )
            if incumbent_metrics is None or candidate_metrics < incumbent_metrics:
                incumbent = candidate
                promotions.append(candidate.candidate_id)
            else:
                _reject(rejections, candidate, "not_strictly_better")
            continue

        if arm == "fides_full_archive":
            # Exploration retention is independent of incumbent promotion.
            archive.append(candidate)

        if incumbent is None or _dominates(candidate, incumbent):
            incumbent = candidate
            promotions.append(candidate.candidate_id)
        else:
            _reject(rejections, candidate, "no_strict_dominance")

    if latest is None:
        raise ValueError("search stopped before any candidate was evaluated")
    selected = latest if arm in ("base", "iterative") else incumbent or latest
    # Preserve the raw candidate in history, but never submit a protected edit
    # to the official harness. An empty prediction records the model failure.
    final_patch = "" if selected.evaluation.protected_paths else selected.patch
    return SearchResult(
        arm=arm,
        final_patch=final_patch,
        candidates=candidates,
        incumbent_id=incumbent.candidate_id if incumbent is not None else None,
        archive_ids=[candidate.candidate_id for candidate in archive],
        promotions=promotions,
        rejections=rejections,
    )
