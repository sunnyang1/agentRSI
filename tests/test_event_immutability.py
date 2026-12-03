"""Regression tests: EventChain incremental-verify cache blind spot.

The verified-prefix fingerprint is ``(event_id, hash, object id)``.
Events are immutable once constructed, so the fingerprint is sound by
construction: an event's content cannot change in place, and replacing
an event object changes its fingerprint entry, forcing a full
re-verification that catches the stale hash.

These tests fail on the unfixed code: in-place payload mutation
succeeds there, and a swapped-in forged event (same id and hash,
tampered payload) passes the cached verify path undetected.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from adl_lite.models import Event, EventChain, EventType


def _build_chain(concept_id: str, n_events: int) -> EventChain:
    chain = EventChain(concept_id=concept_id)
    chain.append(
        Event(
            concept_id=concept_id,
            event_type=EventType.REGISTER,
            actor="system",
            payload={"seq": 0},
        )
    )
    for i in range(1, n_events):
        chain.append(
            Event(
                concept_id=concept_id,
                event_type=EventType.EVIDENCE,
                actor=f"agent_{i % 100}",
                payload={"seq": i, "note": {"inner": [i]}},
            )
        )
    return chain


class TestEventIsFrozen:
    def test_field_assignment_raises(self) -> None:
        event = Event(
            concept_id="frozen",
            event_type=EventType.REGISTER,
            actor="a",
            payload={"amount": 100},
        )
        with pytest.raises(ValidationError):
            event.actor = "mallory"
        with pytest.raises(ValidationError):
            event.hash = "0" * 64
        with pytest.raises(ValidationError):
            event.timestamp = "2025-01-01T00:00:00+00:00"

    def test_payload_mutation_raises(self) -> None:
        event = Event(
            concept_id="frozen",
            event_type=EventType.REGISTER,
            actor="a",
            payload={"amount": 100, "nested": {"x": [1, 2]}},
        )
        with pytest.raises(TypeError):
            event.payload["amount"] = 999999
        with pytest.raises(TypeError):
            event.payload["nested"]["x"] = [9]
        with pytest.raises(TypeError):
            event.payload["nested"]["x"].append(9)
        with pytest.raises(TypeError):
            del event.payload["amount"]
        with pytest.raises(TypeError):
            event.payload.update({"amount": 1})

    def test_payload_list_reads_like_a_list(self) -> None:
        event = Event(
            concept_id="frozen",
            event_type=EventType.REGISTER,
            actor="a",
            payload={"executor_set": ["a", "b"]},
        )
        assert event.payload["executor_set"] == ["a", "b"]
        assert isinstance(event.payload["executor_set"], list)
        assert len(event.payload["executor_set"]) == 2


class TestLongChainTamper:
    def test_in_place_tamper_attempt_raises_and_chain_stays_valid(self) -> None:
        chain = _build_chain("long-tamper", 120)
        assert chain.verify_integrity()  # populates the incremental cache
        with pytest.raises(TypeError):
            chain._events[5].payload["seq"] = 999999
        # Nothing changed, so the chain is still valid.
        assert chain.verify_integrity() is True

    def test_swapped_forged_event_is_detected_on_cached_path(self) -> None:
        chain = _build_chain("long-swap", 120)
        assert chain.verify_integrity()  # populates the incremental cache
        forged = chain._events[5].model_copy(
            update={"payload": {"seq": 999999, "note": {"inner": [5]}}}
        )
        # Same event_id and stored hash, tampered content.
        assert forged.event_id == chain._events[5].event_id
        assert forged.hash == chain._events[5].hash
        chain._events[5] = forged
        assert chain.verify_integrity() is False

    def test_model_copy_keeps_payload_frozen(self) -> None:
        event = Event(
            concept_id="frozen",
            event_type=EventType.REGISTER,
            actor="a",
            payload={"amount": 100},
        )
        copied = event.model_copy(update={"payload": {"amount": 200}})
        assert copied.payload["amount"] == 200
        with pytest.raises(TypeError):
            copied.payload["amount"] = 999999

    def test_append_still_links_event(self) -> None:
        """append() is the privileged linker: it still finalises the
        passed event's previous_event_id / hash in place."""
        chain = EventChain(concept_id="link")
        e1 = Event(concept_id="link", event_type=EventType.REGISTER, actor="a")
        chain.append(e1)
        e2 = Event(concept_id="link", event_type=EventType.VALIDATE, actor="b")
        chain.append(e2)
        assert e2.previous_event_id == e1.event_id
        assert e2.hash != ""
        assert chain.verify_integrity() is True
