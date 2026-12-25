"""CRDT Lattice for ADL Lite derived states."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import IntEnum
from functools import reduce
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..models import EventChain


class StatusOrder(IntEnum):
    """Lattice-ordered status — higher = more progressed."""

    PROVISIONAL = 1
    FORKED = 2
    VALIDATED = 3
    DEPRECATED = 4
    ARCHIVED = 5


# Valid status transitions (CRDT lattice): keys are every status in the
# lattice; values are the statuses reachable from it. Mirrors the
# ``status_transitions`` table in adl_core_ontology.yaml.
_VALID_TRANSITIONS: dict[StatusOrder, frozenset[StatusOrder]] = {
    StatusOrder.PROVISIONAL: frozenset(
        {
            StatusOrder.VALIDATED,
            StatusOrder.DEPRECATED,
            StatusOrder.FORKED,
            StatusOrder.ARCHIVED,
        }
    ),
    StatusOrder.FORKED: frozenset(
        {StatusOrder.VALIDATED, StatusOrder.DEPRECATED, StatusOrder.ARCHIVED}
    ),
    StatusOrder.VALIDATED: frozenset(
        {StatusOrder.DEPRECATED, StatusOrder.FORKED, StatusOrder.ARCHIVED}
    ),
    StatusOrder.DEPRECATED: frozenset({StatusOrder.ARCHIVED}),
    StatusOrder.ARCHIVED: frozenset(),
}


@dataclass(frozen=True)
class CRDTState:
    """CRDT-correct derived state for an ADL capability."""

    status: StatusOrder = StatusOrder.PROVISIONAL
    confidence: float = 0.0
    validator_count: int = 0
    evidence_count: int = 0

    def merge(self, other: CRDTState) -> CRDTState:
        return CRDTState(
            status=max(self.status, other.status),
            confidence=max(self.confidence, other.confidence),
            validator_count=max(self.validator_count, other.validator_count),
            evidence_count=max(self.evidence_count, other.evidence_count),
        )

    @classmethod
    def from_chain(cls, chain: EventChain) -> CRDTState:
        """Derive the CRDT state of an :class:`EventChain`.

        Status and confidence come from the chain's own derivations
        (status LUB, confidence G-Counter max over VALIDATE/SNAPSHOT
        events), ``validator_count`` is the number of *distinct*
        validators, and ``evidence_count`` the number of EVIDENCE events
        — so honest confidence survives poison/spam events in a merge.
        """
        from ..models import EventType

        status = StatusOrder[chain.status.name.upper()]
        confidence = chain.confidence
        validator_count = len(chain.validators)
        evidence_count = sum(1 for e in chain.events if e.event_type == EventType.EVIDENCE)
        return cls(
            status=status,
            confidence=confidence,
            validator_count=validator_count,
            evidence_count=evidence_count,
        )

    def apply_event(self, event_type: str, payload: dict[str, Any]) -> CRDTState:
        from ..models import EventType

        new_status = self.status
        if event_type == EventType.VALIDATE.value and self.status in (
            StatusOrder.PROVISIONAL,
            StatusOrder.FORKED,
        ):
            new_status = StatusOrder.VALIDATED
        elif event_type == EventType.DEPRECATE.value:
            new_status = StatusOrder.DEPRECATED
        elif event_type == EventType.FORK.value and self.status == StatusOrder.PROVISIONAL:
            new_status = StatusOrder.FORKED
        elif event_type == EventType.ARCHIVE.value:
            new_status = StatusOrder.ARCHIVED

        new_confidence = max(self.confidence, float(payload.get("confidence", 0.0)))
        new_validators = self.validator_count + (1 if event_type == EventType.VALIDATE.value else 0)
        new_evidence = self.evidence_count + (1 if event_type == EventType.EVIDENCE.value else 0)

        result = CRDTState(
            status=new_status,
            confidence=new_confidence,
            validator_count=new_validators,
            evidence_count=new_evidence,
        )
        assert result.status >= self.status
        assert result.confidence >= self.confidence
        assert result.validator_count >= self.validator_count
        assert result.evidence_count >= self.evidence_count
        return result


def _merge_two_chains(chain_a, chain_b) -> EventChain:
    from ..models import Event, EventChain

    if chain_a.concept_id != chain_b.concept_id:
        raise ValueError(
            f"Cannot merge chains with different concept_ids: "
            f"{chain_a.concept_id} vs {chain_b.concept_id}"
        )
    event_map: dict[str, Event] = {}
    for event in chain_a.events:
        event_map[event.event_id] = event
    for event in chain_b.events:
        if event.event_id in event_map:
            existing = event_map[event.event_id]
            try:
                existing_ts = datetime.fromisoformat(existing.timestamp)
            except (ValueError, TypeError):
                existing_ts = datetime.min.replace(tzinfo=timezone.utc)
            try:
                new_ts = datetime.fromisoformat(event.timestamp)
            except (ValueError, TypeError):
                new_ts = datetime.min.replace(tzinfo=timezone.utc)
            if new_ts >= existing_ts:
                event_map[event.event_id] = event
        else:
            event_map[event.event_id] = event

    sorted_events = sorted(
        event_map.values(),
        key=lambda e: (
            datetime.fromisoformat(e.timestamp)
            if e.timestamp
            else datetime.min.replace(tzinfo=timezone.utc)
        ),
    )
    merged = EventChain(concept_id=chain_a.concept_id)
    for event in sorted_events:
        merged.append(event)
    return merged


def merge_event_chains(*chains: EventChain) -> EventChain:
    from ..models import EventChain

    if len(chains) == 0:
        raise ValueError("At least one EventChain required")
    if len(chains) >= 2:
        first_id = chains[0].concept_id
        for i, chain in enumerate(chains[1:], start=2):
            if chain.concept_id != first_id:
                raise ValueError(
                    f"Cannot merge chains with different concept_ids: "
                    f"{first_id} (chain 1) vs {chain.concept_id} (chain {i})"
                )
    if len(chains) == 1:
        result = EventChain(concept_id=chains[0].concept_id)
        for event in chains[0].events:
            result.append(event)
        return result
    if len(chains) == 2:
        return _merge_two_chains(chains[0], chains[1])
    return reduce(_merge_two_chains, chains)


def prove_event_chain_multi_way_merge(*chains: EventChain) -> bool:
    """Check the Theorem 9 multi-way merge properties for the given
    chains (commutativity, associativity, idempotence, integrity).

    With no chains, three small demo chains are built and the same
    properties are checked on them. Returns True when every property
    holds; raises AssertionError otherwise.
    """
    from ..models import Event, EventChain, EventType

    demo_chains: list[EventChain] = list(chains)
    if not demo_chains:
        for i, event_type in enumerate(
            (EventType.REGISTER, EventType.VALIDATE, EventType.EVIDENCE)
        ):
            chain = EventChain(concept_id="prove-multi-way")
            chain.append(
                Event(
                    concept_id="prove-multi-way",
                    event_type=event_type,
                    actor=f"agent_{i}",
                    timestamp=f"2025-01-01T{10 + i:02d}:00:00+00:00",
                    payload={"seq": i},
                )
            )
            demo_chains.append(chain)

    concept_ids = {c.concept_id for c in demo_chains}
    assert len(concept_ids) == 1, "all chains must share one concept_id"

    def _ids(chain: EventChain) -> set[str]:
        return {e.event_id for e in chain.events}

    reference = merge_event_chains(*demo_chains)
    assert reference.verify_integrity(), "merged chain must verify"

    # Commutativity: any order merges to the same event set.
    for perm in (
        list(reversed(demo_chains)),
        demo_chains[1:] + demo_chains[:1] if len(demo_chains) > 1 else demo_chains,
    ):
        merged = merge_event_chains(*perm)
        assert _ids(merged) == _ids(reference), "merge must be commutative"
        assert merged.verify_integrity(), "permuted merge must verify"

    # Associativity: fold order must not change the event set.
    if len(demo_chains) >= 3:
        left = merge_event_chains(
            merge_event_chains(demo_chains[0], demo_chains[1]), *demo_chains[2:]
        )
        right = merge_event_chains(demo_chains[0], merge_event_chains(*demo_chains[1:]))
        assert _ids(left) == _ids(right) == _ids(reference), "merge must be associative"

    # Idempotence: merging a chain with itself changes nothing.
    for chain in demo_chains:
        merged = merge_event_chains(chain, chain)
        assert _ids(merged) == _ids(chain), "merge must be idempotent"
        assert merged.length == chain.length, "merge must be idempotent"

    return True
