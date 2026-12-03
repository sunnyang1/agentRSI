"""ADL Lite core data models."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal, SupportsIndex
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from .crdt import StatusOrder

CANON_VERSION = "1.0"

_RE_WIKI_LINK = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]")


def _round_floats(obj: Any, ndigits: int = 6) -> Any:
    if isinstance(obj, float):
        return round(obj, ndigits)
    if isinstance(obj, dict):
        return {k: _round_floats(v, ndigits) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_round_floats(item, ndigits) for item in obj]
    return obj


class FrozenDict(dict):
    """A ``dict`` that refuses in-place mutation.

    Event payloads are frozen at construction (see :func:`_freeze_value`)
    so the incremental integrity cache's fingerprint stays sound: an
    event's content cannot change without the event object itself
    changing. All mutating operations raise :class:`TypeError`;
    ``copy``/``deepcopy`` still work and return frozen copies.
    """

    def __setitem__(self, key: Any, value: Any) -> None:
        raise TypeError("FrozenDict is immutable: build a new event instead")

    def __delitem__(self, key: Any) -> None:
        raise TypeError("FrozenDict is immutable: build a new event instead")

    def clear(self) -> None:
        raise TypeError("FrozenDict is immutable: build a new event instead")

    def pop(self, *args: Any) -> Any:
        raise TypeError("FrozenDict is immutable: build a new event instead")

    def popitem(self) -> Any:
        raise TypeError("FrozenDict is immutable: build a new event instead")

    def setdefault(self, *args: Any) -> Any:
        raise TypeError("FrozenDict is immutable: build a new event instead")

    def update(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError("FrozenDict is immutable: build a new event instead")

    def __ior__(  # type: ignore[override, misc]
        self, value: dict[str, Any] | Iterable[tuple[str, Any]], /
    ) -> FrozenDict:
        # Never returns: the signature only needs to exist so `|=` fails
        # loudly instead of mutating through the base-class slot.
        raise TypeError("FrozenDict is immutable: build a new event instead")

    def __copy__(self) -> FrozenDict:
        return self.__class__(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> FrozenDict:
        import copy as _copy

        result = self.__class__.__new__(self.__class__)
        memo[id(self)] = result
        dict.update(
            result,
            {_copy.deepcopy(k, memo): _copy.deepcopy(v, memo) for k, v in self.items()},
        )
        return result


class FrozenList(list):
    """A ``list`` that refuses in-place mutation (payload values).

    Same contract as :class:`FrozenDict`: reads and equality behave
    exactly like a plain list; every mutating operation raises
    :class:`TypeError`.
    """

    def __setitem__(self, index: Any, value: Any) -> None:
        raise TypeError("FrozenList is immutable: build a new event instead")

    def __delitem__(self, index: Any) -> None:
        raise TypeError("FrozenList is immutable: build a new event instead")

    def append(self, value: Any) -> None:
        raise TypeError("FrozenList is immutable: build a new event instead")

    def extend(self, values: Any) -> None:
        raise TypeError("FrozenList is immutable: build a new event instead")

    def insert(self, index: SupportsIndex, value: Any) -> None:
        raise TypeError("FrozenList is immutable: build a new event instead")

    def pop(self, index: SupportsIndex = -1) -> Any:
        raise TypeError("FrozenList is immutable: build a new event instead")

    def remove(self, value: Any) -> None:
        raise TypeError("FrozenList is immutable: build a new event instead")

    def clear(self) -> None:
        raise TypeError("FrozenList is immutable: build a new event instead")

    def sort(self, **kwargs: Any) -> None:
        raise TypeError("FrozenList is immutable: build a new event instead")

    def reverse(self) -> None:
        raise TypeError("FrozenList is immutable: build a new event instead")

    def __iadd__(  # type: ignore[misc]
        self, values: Iterable[Any], /
    ) -> FrozenList:
        # Never returns: the signature only needs to exist so `+=` fails
        # loudly instead of mutating through the base-class slot.
        raise TypeError("FrozenList is immutable: build a new event instead")

    def __imul__(self, n: SupportsIndex, /) -> FrozenList:
        raise TypeError("FrozenList is immutable: build a new event instead")

    def __copy__(self) -> FrozenList:
        return self.__class__(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> FrozenList:
        import copy as _copy

        result = self.__class__.__new__(self.__class__)
        memo[id(self)] = result
        list.extend(result, (_copy.deepcopy(v, memo) for v in self))
        return result


def _freeze_value(value: Any) -> Any:
    """Recursively freeze a payload value.

    Dicts become :class:`FrozenDict`, lists become :class:`FrozenList`,
    tuples keep their (immutable) type with frozen contents, sets
    become frozensets. Scalars pass through unchanged. Already-frozen
    values are returned as-is.
    """
    if isinstance(value, (FrozenDict, FrozenList)):
        return value
    if isinstance(value, dict):
        return FrozenDict({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return FrozenList(_freeze_value(v) for v in value)
    if isinstance(value, tuple):
        return tuple(_freeze_value(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(v) for v in value)
    return value


class DiscoveryStatus(str, Enum):
    PROVISIONAL = "provisional"
    VALIDATED = "validated"
    DEPRECATED = "deprecated"
    FORKED = "forked"
    ARCHIVED = "archived"


class ADLType(str, Enum):
    DISCOVERY = "discovery"
    CONCEPT = "concept"
    RELATION = "relation"
    EVIDENCE = "evidence"
    FORMAL_SEAL = "formal_seal"


class MechanismType(str, Enum):
    ISOMORPHIC_MAPPING = "isomorphic_mapping"
    ANALOGICAL_TRANSFER = "analogical_transfer"
    COMPOSITIONAL_BLEND = "compositional_blend"
    ABSTRACT_GENERALISATION = "abstract_generalisation"
    EMERGENT_PATTERN = "emergent_pattern"


class EvidenceType(str, Enum):
    VECTOR_CLUSTER = "vector_cluster"
    SIMULATOR_RUN = "simulator_run"
    HUMAN_EXPERT = "human_expert"
    CROSS_REFERENCE = "cross_reference"
    EMPIRICAL_OBSERVATION = "empirical_observation"


class EventType(str, Enum):
    REGISTER = "register"
    VALIDATE = "validate"
    DEPRECATE = "deprecate"
    FORK = "fork"
    ARCHIVE = "archive"
    CALIBRATE = "calibrate"
    RELATE = "relate"
    EVIDENCE = "evidence"
    SEAL = "seal"
    REVOKE = "revoke"
    ANNOUNCE = "announce"
    PUBLISH = "publish"
    SYNC_DASHBOARD = "sync_dashboard"
    LISTEN = "listen"
    SNAPSHOT = "snapshot"
    EXECUTE = "execute"
    ATTEST = "attest"
    EXEC_ANCHOR = "exec_anchor"
    CHALLENGE = "challenge"
    AGENT_REGISTER = "agent_register"
    AGENT_VALIDATE = "agent_validate"
    AGENT_UPDATE = "agent_update"
    AGENT_DEPRECATE = "agent_deprecate"
    TASK_CREATE = "task_create"
    TASK_ASSIGN = "task_assign"
    TASK_CLAIM = "task_claim"
    TASK_SUBMIT = "task_submit"
    TASK_VALIDATE = "task_validate"
    TASK_CLOSE = "task_close"
    MESSAGE = "message"


class Comparator(str, Enum):
    """Closed comparison operators for precondition rules (no eval())."""

    EQ = "eq"
    NEQ = "neq"
    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"
    IN = "in"
    EXISTS = "exists"


class ActionExecStatus(str, Enum):
    PENDING = "pending"
    EXECUTED = "executed"
    FAILED = "failed"


class Determinism(str, Enum):
    DETERMINISTIC = "deterministic"
    STOCHASTIC = "stochastic"
    SIDE_EFFECTING = "side-effecting"


_EAL_REQUIRED_PAYLOAD_FIELDS: dict[EventType, tuple[str, ...]] = {
    EventType.EXECUTE: ("execution_id", "input_commitment", "output_commitment"),
    EventType.ATTEST: ("subject_execution", "method", "verdict"),
    EventType.EXEC_ANCHOR: ("log_merkle_root",),
    EventType.CHALLENGE: ("challenge_id", "phase"),
}

_EAL_PROOF_REQUIRED_TYPES: frozenset[EventType] = frozenset(
    {EventType.EXECUTE, EventType.ATTEST, EventType.CHALLENGE}
)

_CHALLENGE_PHASES: frozenset[str] = frozenset({"open", "reveal", "answer"})
_CHALLENGE_PHASE_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "open": ("seed_commitment", "reveal_deadline", "response_window_s"),
    "reveal": ("seed",),
    "answer": ("output_commitment",),
}


def _challenge_payload_well_formed(payload: dict) -> bool:
    phase = payload.get("phase")
    if phase not in _CHALLENGE_PHASES:
        return False
    for field_name in _CHALLENGE_PHASE_REQUIRED_FIELDS[phase]:
        value = payload.get(field_name)
        if value is None or (isinstance(value, str) and not value.strip()):
            return False
    return True


def _attest_verdict_consistent(payload: dict) -> bool:
    """Axiom 15 for ATTEST events: the verdict must be consistent with the
    replay block / evidence supplied.

    - verdict must be one of confirm / refute / inconclusive;
    - a replay-method ``confirm`` requires a replay block with ``match`` True;
    - a ``refute`` requires evidence — either a non-empty ``evidence_ref``
      or a replay block with ``match`` False.
    """
    verdict = payload.get("verdict")
    if verdict not in ("confirm", "refute", "inconclusive"):
        return False
    replay = payload.get("replay")
    if verdict == "confirm" and payload.get("method") == "replay":
        return isinstance(replay, dict) and replay.get("match") is True
    if verdict == "refute":
        has_evidence_ref = bool(payload.get("evidence_ref"))
        replay_mismatch = isinstance(replay, dict) and replay.get("match") is False
        return has_evidence_ref or replay_mismatch
    return True


def _eal13_missing_fields(event: Event) -> list[str]:
    """Required EAL payload fields (axiom 13) missing/empty on *event*."""
    if not isinstance(event.payload, dict):
        return []
    required = _EAL_REQUIRED_PAYLOAD_FIELDS.get(event.event_type)
    if required is None:
        return []
    missing = []
    for field_name in required:
        value = event.payload.get(field_name)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(field_name)
    return missing


def _eal14_missing_proof(event: Event) -> bool:
    """True when *event* is of a proof-required type but carries no usable
    LD-Proof (axiom 14)."""
    if event.event_type not in _EAL_PROOF_REQUIRED_TYPES:
        return False
    proof = event.proof
    return not (isinstance(proof, dict) and proof.get("type") and proof.get("proofValue"))


def _eal15_violated(event: Event) -> bool:
    """True when *event* violates axiom 15 (verdict / phase consistency)."""
    if not isinstance(event.payload, dict):
        return False
    if event.event_type is EventType.ATTEST:
        return not _attest_verdict_consistent(event.payload)
    if event.event_type is EventType.CHALLENGE:
        return not _challenge_payload_well_formed(event.payload)
    return False


_ACTION_EVENT_TYPES: frozenset[EventType] = frozenset(
    {
        EventType.ANNOUNCE,
        EventType.PUBLISH,
        EventType.SYNC_DASHBOARD,
        EventType.LISTEN,
    }
)

# Chains at or above this length use the incremental integrity cache:
# re-verifying only newly appended events. Shorter chains always verify
# in full, so in-place tampering of a small chain is always detected.
_INCREMENTAL_VERIFY_MIN_LEN = 100


class Event(BaseModel):
    """One append-only fact in an :class:`EventChain`.

    Events are immutable once constructed (``frozen=True`` plus a
    deep-frozen :attr:`payload`): the incremental integrity cache's
    fingerprint is ``(event_id, hash, object id)``, and that fingerprint
    is sound only because an event's content cannot change in place.
    The single privileged writer is :meth:`EventChain.append`, which
    finalises linkage fields (``previous_event_id``, ``_prev_hash``,
    ``timestamp`` clamp, ``hash``) via ``object.__setattr__`` before the
    event joins the chain; every other write path must build a new event
    (``model_copy(update=...)``) instead of mutating one.
    """

    model_config = ConfigDict(frozen=True)

    event_id: str = Field(default_factory=lambda: uuid4().hex)
    concept_id: str = Field(...)
    event_type: EventType = Field(...)
    actor: str = Field(default="system")
    reasoning: str = Field(default="")
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    payload: dict[str, Any] = Field(default_factory=dict)
    previous_event_id: str | None = Field(default=None)
    hash: str = Field(default="")
    signature: str = Field(default="")
    proof: dict[str, Any] | None = Field(default=None)
    _prev_hash: str = PrivateAttr(default="")

    @field_validator("payload", mode="after")
    @classmethod
    def _freeze_payload(cls, v: dict[str, Any]) -> dict[str, Any]:
        frozen = _freeze_value(v)
        assert isinstance(frozen, dict)
        return frozen

    def model_post_init(self, __context, /) -> None:
        if not self.hash:
            # Frozen models reject normal attribute assignment, even here.
            object.__setattr__(self, "hash", self._compute_hash())

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Event:
        """Copy the event, re-freezing the payload.

        ``BaseModel.model_copy`` does not re-run validators, so a copy
        made with a fresh ``payload`` would otherwise carry a mutable
        plain dict. The copy keeps the original's hash and linkage.
        """
        copied = super().model_copy(update=update, deep=deep)
        object.__setattr__(copied, "payload", _freeze_value(copied.payload))
        return copied

    def _compute_hash(self) -> str:
        event_type_value = (
            self.event_type.value
            if isinstance(self.event_type, EventType)
            else str(self.event_type)
        )
        content = {
            "event_id": self.event_id,
            "concept_id": self.concept_id,
            "event_type": event_type_value,
            "actor": self.actor,
            "timestamp": self.timestamp,
            "payload": _round_floats(self.payload),
            "previous_event_id": self.previous_event_id,
            "prev_hash": self._prev_hash,
            "canon_version": CANON_VERSION,
        }
        return hashlib.sha256(
            json.dumps(content, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()


class EventChain:
    def __init__(
        self,
        concept_id: str,
        events: list[Event] | None = None,
        markdown_body: str = "",
        source_path: str | None = None,
    ) -> None:
        self.concept_id = concept_id
        self.markdown_body = markdown_body
        self.source_path = source_path
        self._events_lock = threading.RLock()
        self._cache_lock = threading.RLock()
        self._cached_status: DiscoveryStatus = DiscoveryStatus.PROVISIONAL
        self._cached_status_order: int = 0
        self._cached_confidence: float = 0.0
        # Incremental integrity cache: fingerprint of the verified prefix.
        # Each entry is (event_id, stored hash, object id). Events are
        # immutable, so content cannot change in place; the object id
        # additionally forces a full re-verification if an event object
        # is replaced by a forged copy carrying the same id and hash.
        # Only populated by a successful full verification of a long
        # chain; see verify_integrity().
        self._verified_len: int = 0
        self._verified_fingerprint: list[tuple[str, str, int]] = []
        self._verified_seen_ids: set[str] = set()
        self._verified_last_dt: datetime | None = None
        self._events: list[Event] = []
        if events:
            for e in events:
                self.append(e)

    def append(self, event: Event) -> None:
        """Append an event, finalising its linkage fields in place.

        This is the single privileged writer for events: it sets
        ``previous_event_id``, ``_prev_hash``, the timestamp clamp and
        ``hash`` on the passed event via ``object.__setattr__`` (frozen
        models reject normal assignment). Callers keep the same object,
        now linked into the chain. Every other write path must build a
        new event instead of mutating one.
        """
        if event.concept_id != self.concept_id:
            raise ValueError(
                f"Event concept_id {event.concept_id} != chain concept_id {self.concept_id}"
            )
        if self._events:
            prev_event = self._events[-1]
            object.__setattr__(event, "previous_event_id", prev_event.event_id)
            event._prev_hash = prev_event.hash
            object.__setattr__(event, "timestamp", max(event.timestamp, prev_event.timestamp))
            object.__setattr__(event, "hash", "")
            event.model_post_init(None)
        else:
            object.__setattr__(event, "previous_event_id", None)
            event._prev_hash = ""
            object.__setattr__(event, "hash", "")
            event.model_post_init(None)
        self._events.append(event)
        self._update_crdt_caches(event)

    def _update_crdt_caches(self, event: Event) -> None:
        type_to_status = {
            EventType.REGISTER: DiscoveryStatus.PROVISIONAL,
            EventType.VALIDATE: DiscoveryStatus.VALIDATED,
            EventType.DEPRECATE: DiscoveryStatus.DEPRECATED,
            EventType.FORK: DiscoveryStatus.FORKED,
            EventType.ARCHIVE: DiscoveryStatus.ARCHIVED,
        }
        if event.event_type in type_to_status:
            status = type_to_status[event.event_type]
            order = StatusOrder[status.name.upper()].value
            if order > self._cached_status_order:
                self._cached_status_order = order
                self._cached_status = DiscoveryStatus[StatusOrder(order).name]
        if event.event_type in (EventType.VALIDATE, EventType.SNAPSHOT):
            val = min(1.0, max(0.0, float(event.payload.get("confidence", 0.0))))
            self._cached_confidence = max(self._cached_confidence, val)

    def _invalidate_caches(self) -> None:
        """Drop the derived status/confidence caches (e.g. after direct
        ``_events`` replacement); they are recomputed lazily on next access."""
        self._cached_status = DiscoveryStatus.PROVISIONAL
        self._cached_status_order = 0
        self._cached_confidence = 0.0
        self._invalidate_verify_cache()

    def _invalidate_verify_cache(self) -> None:
        """Drop the incremental integrity cache so the next
        :meth:`verify_integrity` call re-verifies the whole chain."""
        self._verified_len = 0
        self._verified_fingerprint = []
        self._verified_seen_ids = set()
        self._verified_last_dt = None

    def _rebuild_crdt_caches(self) -> None:
        """Recompute the derived caches from the current ``_events`` list."""
        self._invalidate_caches()
        for event in self._events:
            self._update_crdt_caches(event)

    @property
    def events(self) -> list[Event]:
        return list(self._events)

    @property
    def length(self) -> int:
        return len(self._events)

    def __len__(self) -> int:
        return len(self._events)

    def __iter__(self):
        return iter(list(self._events))

    def __getitem__(self, index: int) -> Event:
        return self._events[index]

    @property
    def status(self) -> DiscoveryStatus:
        if self._events and self._cached_status_order == 0:
            return self._compute_status_from_events()
        return self._cached_status

    def _compute_status_from_events(self) -> DiscoveryStatus:
        max_order = 0
        type_to_status = {
            EventType.REGISTER: DiscoveryStatus.PROVISIONAL,
            EventType.VALIDATE: DiscoveryStatus.VALIDATED,
            EventType.DEPRECATE: DiscoveryStatus.DEPRECATED,
            EventType.FORK: DiscoveryStatus.FORKED,
            EventType.ARCHIVE: DiscoveryStatus.ARCHIVED,
        }
        for event in self._events:
            if event.event_type in type_to_status:
                status = type_to_status[event.event_type]
                order = StatusOrder[status.name.upper()].value
                max_order = max(max_order, order)
        if max_order == 0:
            return DiscoveryStatus.PROVISIONAL
        return DiscoveryStatus[StatusOrder(max_order).name]

    @property
    def confidence(self) -> float:
        if self._events and self._cached_confidence == 0.0:
            return self._compute_confidence_from_events()
        return self._cached_confidence

    def _compute_confidence_from_events(self) -> float:
        max_conf = 0.0
        for event in self._events:
            if event.event_type in (EventType.VALIDATE, EventType.SNAPSHOT):
                val = min(1.0, max(0.0, float(event.payload.get("confidence", 0.0))))
                max_conf = max(max_conf, val)
        return max_conf

    @property
    def validators(self) -> list[str]:
        return list(
            dict.fromkeys(e.actor for e in self._events if e.event_type == EventType.VALIDATE)
        )

    @property
    def created_at(self) -> str:
        if self._events:
            return self._events[0].timestamp
        return datetime.now(timezone.utc).isoformat()

    @property
    def updated_at(self) -> str:
        if self._events:
            return self._events[-1].timestamp
        return self.created_at

    def _parse_event_dt(self, ts: str) -> datetime:
        try:
            return datetime.fromisoformat(ts)
        except (ValueError, TypeError):
            return datetime.min.replace(tzinfo=timezone.utc)

    def _verify_events(
        self,
        events: list[Event],
        start: int,
        seen: set[str],
        last_dt: datetime | None,
        allow_archive_gap: bool,
    ) -> tuple[bool, set[str], datetime | None]:
        """Verify ``events[start:]`` against the 12 base axioms plus EAL
        conditional axioms 13–15.

        ``seen`` / ``last_dt`` carry the state of the already-verified
        prefix so a caller can verify only a suffix. Returns
        ``(ok, seen, last_dt)``; on failure ``ok`` is False and the
        returned state must not be cached.
        """
        archive_gap = allow_archive_gap and any(
            e.event_type is EventType.ARCHIVE
            and isinstance(e.payload, dict)
            and isinstance(e.payload.get("archived_count"), int)
            and e.payload["archived_count"] > 0
            for e in events
        )
        for i in range(start, len(events)):
            event = events[i]
            if i == 0:
                if event.previous_event_id is not None:
                    return False, seen, last_dt
            else:
                prev_event = events[i - 1]
                # A chain archived to cold storage keeps only genesis plus
                # the hot tail: the first hot event links to the last
                # archived event, not to genesis. That single gap is
                # expected (and is re-checked against the archive file by
                # verify_integrity(full=True)); every other link must hold.
                if not (archive_gap and i == 1):
                    if event.previous_event_id != prev_event.event_id:
                        return False, seen, last_dt
                    if event._prev_hash != prev_event.hash:
                        return False, seen, last_dt
            if event.concept_id != self.concept_id:
                return False, seen, last_dt
            try:
                expected_hash = event._compute_hash()
            except Exception:
                return False, seen, last_dt
            if event.hash != expected_hash:
                return False, seen, last_dt
            if event.event_id in seen:
                return False, seen, last_dt
            seen.add(event.event_id)
            if not event.actor or not str(event.actor).strip():
                return False, seen, last_dt
            ts = self._parse_event_dt(event.timestamp)
            if last_dt is not None and ts < last_dt:
                return False, seen, last_dt
            last_dt = ts
            if not isinstance(event.payload, dict):
                return False, seen, last_dt
            if event.event_type in _ACTION_EVENT_TYPES and not event.payload.get("action"):
                return False, seen, last_dt
            if not event.hash or len(event.hash) != 64:
                return False, seen, last_dt
            if i > 0 and not event.previous_event_id:
                return False, seen, last_dt
            if not isinstance(event.event_type, EventType):
                return False, seen, last_dt
            if _eal13_missing_fields(event):
                return False, seen, last_dt
            if _eal14_missing_proof(event):
                return False, seen, last_dt
            if _eal15_violated(event):
                return False, seen, last_dt
        return True, seen, last_dt

    def _verify_integrity_full(self, events: list[Event]) -> bool:
        """Full verification, consulting cold-storage archives when the
        hot chain contains an ARCHIVE event.

        The archive file named by the latest ARCHIVE event must hash to
        its recorded pointer and contain exactly ``archived_count``
        events; the reconstructed chain (genesis + archived + hot tail)
        must then pass every axiom. Archive pointers carried by ARCHIVE
        events *inside* the archive file are historical and are not
        re-checked — the file they pointed at has been superseded.
        """
        if not events:
            return True
        archive_events = [
            e
            for e in events
            if e.event_type is EventType.ARCHIVE
            and isinstance(e.payload, dict)
            and isinstance(e.payload.get("archived_count"), int)
            and e.payload["archived_count"] > 0
        ]
        if not archive_events:
            ok, _, _ = self._verify_events(events, 0, set(), None, False)
            return ok
        latest = archive_events[-1]
        pointer = latest.payload.get("archive_pointer") or ""
        archive_file = latest.payload.get("archive_file") or ""
        if not pointer or not archive_file:
            return False
        try:
            from .cold_storage import ColdStorage

            if not ColdStorage.verify_archive(str(pointer), archive_file):
                return False
            archived = ColdStorage._read_events(Path(archive_file))
        except Exception:
            return False
        if len(archived) != latest.payload["archived_count"]:
            return False
        reconstructed = [events[0]] + archived + events[1:]
        ok, _, _ = self._verify_events(reconstructed, 0, set(), None, False)
        return ok

    def verify_integrity(self, full: bool = False, registry=None) -> bool:
        """Validate the chain against the 12 base axioms plus EAL
        conditional axioms 13–15 (evidence schema, LD-Proof presence,
        verdict consistency — applied to EXECUTE/ATTEST/EXEC_ANCHOR/
        CHALLENGE events only).

        With ``full=True`` an archived chain is verified against its
        cold-storage archive file; otherwise the archive file is not
        consulted and the single linkage gap it leaves in the hot chain
        is allowed. For long chains the verification is incremental:
        once a prefix has been verified, only newly appended events are
        re-checked, provided the prefix fingerprint (event ids, hashes
        and object ids) is unchanged. The fingerprint is sound because
        events are immutable: content cannot change in place, and
        replacing an event object changes its fingerprint entry, so
        either case falls back to a full verification. Direct mutation
        of ``_events`` (deletion, insertion, replacement) likewise
        falls back to a full verification; chains below
        ``_INCREMENTAL_VERIFY_MIN_LEN`` events always verify in full.
        """
        events = list(self._events)
        if full:
            return self._verify_integrity_full(events)
        if not events:
            return True
        fingerprint = [(e.event_id, e.hash, id(e)) for e in events]
        if (
            len(events) >= _INCREMENTAL_VERIFY_MIN_LEN
            and self._verified_len >= _INCREMENTAL_VERIFY_MIN_LEN
            and self._verified_len <= len(events)
            and self._verified_fingerprint == fingerprint[: self._verified_len]
        ):
            ok, seen, last_dt = self._verify_events(
                events,
                self._verified_len,
                set(self._verified_seen_ids),
                self._verified_last_dt,
                True,
            )
            if ok:
                self._verified_fingerprint = fingerprint
                self._verified_seen_ids = seen
                self._verified_last_dt = last_dt
                self._verified_len = len(events)
                return True
            self._invalidate_verify_cache()
            return False
        ok, seen, last_dt = self._verify_events(events, 0, set(), None, True)
        if ok and len(events) >= _INCREMENTAL_VERIFY_MIN_LEN:
            self._verified_fingerprint = fingerprint
            self._verified_seen_ids = seen
            self._verified_last_dt = last_dt
            self._verified_len = len(events)
        elif not ok:
            self._invalidate_verify_cache()
        return ok

    # -- Well-formedness report (Theorem 7, axioms 1–15) -------------------

    def _check_wf1_genesis_anchoring(self) -> list[str]:
        events = self._events
        if events and events[0].previous_event_id is not None:
            return [events[0].event_id]
        return []

    def _check_wf2_shared_concept(self) -> list[str]:
        return [e.event_id for e in self._events if e.concept_id != self.concept_id]

    def _check_wf3_cryptographic_linkage(self) -> list[str]:
        events = self._events
        archive_gap = any(
            e.event_type is EventType.ARCHIVE
            and isinstance(e.payload, dict)
            and isinstance(e.payload.get("archived_count"), int)
            and e.payload["archived_count"] > 0
            for e in events
        )
        violations = []
        for i in range(1, len(events)):
            if archive_gap and i == 1:
                continue
            prev_event = events[i - 1]
            if (
                events[i].previous_event_id != prev_event.event_id
                or events[i]._prev_hash != prev_event.hash
            ):
                violations.append(events[i].event_id)
        return violations

    def _check_wf4_hash_correctness(self) -> list[str]:
        violations = []
        for e in self._events:
            try:
                expected = e._compute_hash()
            except Exception:
                violations.append(e.event_id)
                continue
            if e.hash != expected:
                violations.append(e.event_id)
        return violations

    def _check_wf5_distinct_event_ids(self) -> list[str]:
        seen: set[str] = set()
        duplicates: set[str] = set()
        for e in self._events:
            if e.event_id in seen:
                duplicates.add(e.event_id)
            seen.add(e.event_id)
        return sorted(duplicates)

    def _check_wf6_non_empty_actor(self) -> list[str]:
        return [e.event_id for e in self._events if not e.actor or not str(e.actor).strip()]

    def _check_wf7_timestamp_monotonicity(self) -> list[str]:
        violations = []
        last_dt: datetime | None = None
        for e in self._events:
            ts = self._parse_event_dt(e.timestamp)
            if last_dt is not None and ts < last_dt:
                violations.append(e.event_id)
            last_dt = ts
        return violations

    def _check_wf8_payload_schema(self) -> list[str]:
        return [e.event_id for e in self._events if not isinstance(e.payload, dict)]

    def _check_wf9_action_preconditions(self) -> list[str]:
        return [
            e.event_id
            for e in self._events
            if e.event_type in _ACTION_EVENT_TYPES
            and (not isinstance(e.payload, dict) or not e.payload.get("action"))
        ]

    def _check_wf10_hash_algorithm(self) -> list[str]:
        violations = []
        for e in self._events:
            h = e.hash
            if not h or len(h) != 64 or any(c not in "0123456789abcdef" for c in h.lower()):
                violations.append(e.event_id)
        return violations

    def _check_wf11_canonical_fields(self) -> list[str]:
        return [e.event_id for e in self._events[1:] if not e.previous_event_id]

    def _check_wf12_event_type_valid(self) -> list[str]:
        return [e.event_id for e in self._events if not isinstance(e.event_type, EventType)]

    def _check_wf13_evidence_schema(self) -> list[str]:
        return [e.event_id for e in self._events if _eal13_missing_fields(e)]

    def _check_wf14_proof_presence(self) -> list[str]:
        return [e.event_id for e in self._events if _eal14_missing_proof(e)]

    def _check_wf15_verdict_consistency(self) -> list[str]:
        return [e.event_id for e in self._events if _eal15_violated(e)]

    def well_formedness_report(self) -> dict[str, list[str]]:
        """Per-axiom well-formedness report (Theorem 7, axioms 1–15).

        Each key maps to the list of ``event_id``\\ s violating that
        axiom; an empty list means the axiom holds for the whole chain.
        """
        return {
            "axiom_1_genesis_anchoring": self._check_wf1_genesis_anchoring(),
            "axiom_2_shared_concept": self._check_wf2_shared_concept(),
            "axiom_3_cryptographic_linkage": self._check_wf3_cryptographic_linkage(),
            "axiom_4_hash_correctness": self._check_wf4_hash_correctness(),
            "axiom_5_distinct_event_ids": self._check_wf5_distinct_event_ids(),
            "axiom_6_non_empty_actor": self._check_wf6_non_empty_actor(),
            "axiom_7_timestamp_monotonicity": self._check_wf7_timestamp_monotonicity(),
            "axiom_8_payload_schema": self._check_wf8_payload_schema(),
            "axiom_9_action_preconditions": self._check_wf9_action_preconditions(),
            "axiom_10_hash_algorithm": self._check_wf10_hash_algorithm(),
            "axiom_11_canonical_fields": self._check_wf11_canonical_fields(),
            "axiom_12_event_type_valid": self._check_wf12_event_type_valid(),
            "axiom_13_evidence_schema": self._check_wf13_evidence_schema(),
            "axiom_14_proof_presence": self._check_wf14_proof_presence(),
            "axiom_15_verdict_consistency": self._check_wf15_verdict_consistency(),
        }

    def integrity_violations(self) -> list[str]:
        """Human-readable list of well-formedness violations, one string
        per (axiom, event) pair, e.g. ``"axiom_6_non_empty_actor: ..."``."""
        violations = []
        for axiom, event_ids in self.well_formedness_report().items():
            for event_id in event_ids:
                violations.append(f"{axiom}: event {event_id} violates {axiom}")
        return violations

    # -- Confidence aggregation (delegates to adl_lite.calibration) ---------

    def aggregated_confidence(self) -> float:
        """Bonus-formula aggregate γ_agg(C) over VALIDATE events (O(N);
        see :func:`adl_lite.calibration.aggregated_confidence`)."""
        from .calibration import aggregated_confidence as _aggregated_confidence

        return _aggregated_confidence(list(self._events))

    def calibrated_confidence(self, calibrator: Any = None) -> float:
        """Per-actor accuracy-weighted confidence γ_cal(C)."""
        from .calibration import MARGINCalibrator
        from .calibration import calibrated_confidence as _calibrated_confidence

        if calibrator is None:
            calibrator = MARGINCalibrator()
        return _calibrated_confidence(list(self._events), calibrator)

    def ewma_confidence(self, alpha: float = 0.3) -> float:
        """EWMA-calibrated confidence γ_ewma(C)."""
        from .calibration import ewma_confidence as _ewma_confidence

        return _ewma_confidence(list(self._events), alpha=alpha)

    def context_calibrated_confidence(self, calibrator: Any, context: str = "general") -> float:
        """Context-scoped calibrated confidence γ_ctx(C)."""
        from .calibration import context_calibrated_confidence as _context_calibrated

        return _context_calibrated(list(self._events), calibrator, context=context)

    def band_calibrated_confidence(
        self,
        calibrator: Any = None,
        bands: list[tuple[float, float, float]] | None = None,
    ) -> float:
        """Epistemic-band calibrated confidence γ_band(C)."""
        from .calibration import band_calibrated_confidence as _band_calibrated

        return _band_calibrated(list(self._events), calibrator, bands=bands)

    # -- Cold-storage wrappers ----------------------------------------------

    def archive(
        self,
        keep_last_n: int = 10,
        compressed: bool = False,
        base_dir: str | Path | None = None,
    ) -> Event | None:
        """Archive this chain to cold storage (see
        :meth:`adl_lite.cold_storage.ColdStorage.archive`)."""
        from .cold_storage import ColdStorage

        storage = ColdStorage(base_dir) if base_dir is not None else ColdStorage()
        return storage.archive(self, keep_last_n=keep_last_n, compressed=compressed)

    def unarchive(self, base_dir: str | Path | None = None) -> list[Event]:
        """Read this chain's cold-storage archive back as Event objects."""
        from .cold_storage import ColdStorage

        storage = ColdStorage(base_dir) if base_dir is not None else ColdStorage()
        return storage.unarchive(self.concept_id)

    def history(self) -> list[dict[str, Any]]:
        return [
            {
                "event_id": e.event_id,
                "event_type": e.event_type.value,
                "actor": e.actor,
                "reasoning": e.reasoning,
                "timestamp": e.timestamp,
                "hash": e.hash,
                "payload": e.payload,
            }
            for e in self._events
        ]


class ProvisionalNames(BaseModel):
    zh: str | None = None
    en: str | None = None


_STATUS_BADGES: dict[DiscoveryStatus, str] = {
    DiscoveryStatus.PROVISIONAL: "🟡",
    DiscoveryStatus.VALIDATED: "🟢",
    DiscoveryStatus.DEPRECATED: "🟠",
    DiscoveryStatus.FORKED: "🔀",
    DiscoveryStatus.ARCHIVED: "⚫",
}


class ADLFrontMatter(BaseModel):
    adl_type: ADLType = Field(...)
    adl_id: str = Field(..., pattern=r"^[a-zA-Z0-9_-]+$")
    status: DiscoveryStatus = Field(default=DiscoveryStatus.PROVISIONAL)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    novelty: float = Field(default=0.0, ge=0.0, le=1.0)
    domain: str = Field(default="")
    mechanism: MechanismType | None = None
    scope: str = Field(default="public")
    validators: list[str] = Field(default_factory=list)
    provisional_names: ProvisionalNames = Field(default_factory=ProvisionalNames)
    evidence_refs: list[str] = Field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None
    l2_template: str | bool | None = None

    @field_validator("scope")
    @classmethod
    def validate_scope(cls, v: str) -> str:
        valid_prefixes = ("public", "private/", "user/", "shared/")
        if not any(v.startswith(p) for p in valid_prefixes):
            raise ValueError(f"Scope must start with one of {valid_prefixes}, got: {v}")
        return v

    @property
    def validator_count(self) -> int:
        return len(self.validators)

    @property
    def is_public(self) -> bool:
        return self.scope == "public"

    @property
    def is_private(self) -> bool:
        return self.scope.startswith("private/")

    @property
    def status_badge(self) -> str:
        return _STATUS_BADGES.get(self.status, "⚪")

    def identity_dict(self) -> dict[str, str]:
        """Identity constants needed to rebuild this front matter from a
        replayed chain (see :meth:`from_chain`)."""
        return {"scope": self.scope, "domain": self.domain}

    @classmethod
    def from_chain(
        cls, chain: EventChain, adl_type: ADLType, identity: dict[str, Any]
    ) -> ADLFrontMatter:
        """Derive front matter from an :class:`EventChain`.

        Status, confidence, validators, and timestamps come from the chain;
        identity constants (domain, scope) come from ``identity`` — usually
        the stored document's :meth:`identity_dict`.
        """
        return cls(
            adl_type=adl_type,
            adl_id=chain.concept_id,
            status=chain.status,
            confidence=chain.confidence,
            domain=identity.get("domain", ""),
            scope=identity.get("scope", "public"),
            validators=chain.validators,
            created_at=chain.created_at,
            updated_at=chain.updated_at,
        )


class ConceptSkeleton(BaseModel):
    adl_id: str
    semantic_type: ADLType
    domain_tag: str
    status: DiscoveryStatus
    scope: str
    relation_summary: list[str] = Field(default_factory=list)
    evidence_count: int = 0
    confidence: float = 0.0
    novelty: float = 0.0
    tenant_id: str | None = None


@dataclass
class ValidationResult:
    path: str
    severity: str
    message: str

    def __str__(self) -> str:
        return f"[{self.severity}] {self.path}: {self.message}"


# ---------------------------------------------------------------------------
# L3/L4 blocks
# ---------------------------------------------------------------------------


class ADLBlock(BaseModel):
    """Base class for L3 ADL blocks (relation / evidence / seal / execution)."""

    block_type: str = "base"


class ADLRelationBlock(ADLBlock):
    block_type: Literal["relation"] = "relation"
    source: str = ""
    relation: str = ""
    target: str = ""
    mapping_type: str | None = None
    confidence: float = 1.0


class ADLEvidenceBlock(ADLBlock):
    block_type: Literal["evidence"] = "evidence"
    evidence_type: EvidenceType = EvidenceType.EMPIRICAL_OBSERVATION
    data_ref: str = ""
    description: str | None = None
    confidence: float = 1.0
    observed_at: str | None = None


class ADLFormalSealBlock(ADLBlock):
    block_type: Literal["seal"] = "seal"
    assertion: str = ""
    language: str = "lean4"
    proof_ref: str | None = None
    status: str = "pending"
    verified_by: str | None = None


class ADLExecutionInvocation(BaseModel):
    type: str = "cli"
    command: str = ""
    timeout_ms: int = 5000


class ADLExecutionTestVector(BaseModel):
    input_commitment: str
    expected_output_commitment: str


class ADLExecutionBlock(ADLBlock):
    block_type: Literal["execution"] = "execution"
    invocation: ADLExecutionInvocation
    determinism: Determinism = Determinism.DETERMINISTIC
    properties: list[str] = Field(default_factory=list)
    test_vectors: list[ADLExecutionTestVector] = Field(default_factory=list)


# Discriminated union so ``model_dump_json`` preserves block subclasses and
# ``ADLDocument(**data)`` round-trips them (used by WarmIndex storage).
ADLBlockT = Annotated[
    ADLRelationBlock | ADLEvidenceBlock | ADLFormalSealBlock | ADLExecutionBlock,
    Field(discriminator="block_type"),
]


class PreconditionRule(BaseModel):
    """A single precondition: ``field <comparator> value`` evaluated against
    an :class:`ADLFrontMatter`. No ``eval()`` — see :class:`Comparator`."""

    field: str
    comparator: Comparator
    value: Any = None

    def check(self, front_matter: ADLFrontMatter) -> bool:
        actual = getattr(front_matter, self.field, None)
        if self.comparator is Comparator.EXISTS:
            return actual is not None
        if actual is None:
            return False
        try:
            if self.comparator is Comparator.EQ:
                return bool(actual == self.value)
            if self.comparator is Comparator.NEQ:
                return bool(actual != self.value)
            if self.comparator is Comparator.GT:
                return bool(actual > self.value)
            if self.comparator is Comparator.GTE:
                return bool(actual >= self.value)
            if self.comparator is Comparator.LT:
                return bool(actual < self.value)
            if self.comparator is Comparator.LTE:
                return bool(actual <= self.value)
            if self.comparator is Comparator.IN:
                if isinstance(self.value, (list, tuple, set, frozenset)):
                    return actual in self.value
                return bool(actual == self.value)
        except TypeError:
            return False
        return False


class ActionDef(BaseModel):
    """An action definition loaded from the ontology registry."""

    name: str
    description: str = ""
    allowed_on: list[str] = Field(default_factory=list)
    triggers_transition: str | None = None
    required_params: list[str] = Field(default_factory=list)
    preconditions: list[PreconditionRule] = Field(default_factory=list)
    side_effects: list[str] = Field(default_factory=list)


class ExecutionEntry(BaseModel):
    """One entry in an action block's execution log."""

    side_effect: str
    result: str
    detail: str = ""


class ADLActionBlock(BaseModel):
    """An L4 ``adl:action`` block: a typed action awaiting execution."""

    action: str = ""
    actor: str = ""
    reasoning: str = ""
    timestamp: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    exec_status: ActionExecStatus = ActionExecStatus.PENDING
    execution_log: list[ExecutionEntry] = Field(default_factory=list)
    action_block_id: str = ""


# Lifecycle event synthesized in ``ADLDocument.event_chain`` for a
# non-provisional front-matter status (provisional needs no second event:
# the genesis SNAPSHOT already represents it).
_STATUS_EVENT_TYPES: dict[DiscoveryStatus, EventType] = {
    DiscoveryStatus.VALIDATED: EventType.VALIDATE,
    DiscoveryStatus.DEPRECATED: EventType.DEPRECATE,
    DiscoveryStatus.FORKED: EventType.FORK,
    DiscoveryStatus.ARCHIVED: EventType.ARCHIVE,
}

# Event types an L4 action block cannot be synthesized into: their
# ``verify_integrity`` axioms require payload fields / LD-Proofs that a
# plain action block does not carry.
_EAL_EVENT_TYPES: frozenset[EventType] = frozenset(
    {
        EventType.EXECUTE,
        EventType.ATTEST,
        EventType.EXEC_ANCHOR,
        EventType.CHALLENGE,
    }
)


class ADLDocument(BaseModel):
    """A parsed ADL document: L1 front matter (derived snapshot), L2 Markdown
    body, L3 semantic blocks, and L4 action blocks.

    The front matter is a *derived snapshot* of the event chain, not the
    source of truth: mutate the chain via ``event_chain.append()``, then call
    :meth:`refresh_snapshot` to update the derived view.
    """

    front_matter: ADLFrontMatter
    markdown_body: str = ""
    adl_blocks: list[ADLBlockT] = Field(default_factory=list)
    action_blocks: list[ADLActionBlock] = Field(default_factory=list)
    source_path: str | None = None

    _event_chain: EventChain | None = PrivateAttr(default=None)

    def __init__(self, **data: Any) -> None:
        # Back-compat aliases used by older call sites / tests.
        chain = data.pop("event_chain", None)
        if "body" in data and "markdown_body" not in data:
            data["markdown_body"] = data.pop("body")
        if "l3_blocks" in data and "adl_blocks" not in data:
            data["adl_blocks"] = data.pop("l3_blocks")
        if "l4_blocks" in data and "action_blocks" not in data:
            data["action_blocks"] = data.pop("l4_blocks")
        super().__init__(**data)
        if chain is not None:
            self._event_chain = chain

    @property
    def adl_id(self) -> str:
        return self.front_matter.adl_id

    @property
    def scope(self) -> str:
        return self.front_matter.scope

    @property
    def status(self) -> DiscoveryStatus:
        return self.front_matter.status

    @property
    def concept_name(self) -> str:
        names = self.front_matter.provisional_names
        return names.en or names.zh or self.adl_id

    @property
    def relations(self) -> list[ADLRelationBlock]:
        return [b for b in self.adl_blocks if isinstance(b, ADLRelationBlock)]

    @property
    def evidence(self) -> list[ADLEvidenceBlock]:
        return [b for b in self.adl_blocks if isinstance(b, ADLEvidenceBlock)]

    @property
    def seals(self) -> list[ADLFormalSealBlock]:
        return [b for b in self.adl_blocks if isinstance(b, ADLFormalSealBlock)]

    @property
    def wiki_links(self) -> list[str]:
        return _RE_WIKI_LINK.findall(self.markdown_body)

    @property
    def actions(self) -> list[ADLActionBlock]:
        """Alias for :attr:`action_blocks` (L4 action blocks)."""
        return self.action_blocks

    @property
    def pending_actions(self) -> list[ADLActionBlock]:
        return [a for a in self.action_blocks if a.exec_status == ActionExecStatus.PENDING]

    @property
    def execution_spec(self) -> ADLExecutionBlock | None:
        for block in self.adl_blocks:
            if isinstance(block, ADLExecutionBlock):
                return block
        return None

    @property
    def event_chain(self) -> EventChain:
        """The document's persistent event chain.

        Lazily built from the front matter (a derived snapshot) and the
        L4 action blocks, so a document constructed from front matter
        alone still carries the events the exporters/importers expect:

        * one genesis ``SNAPSHOT`` event (actor ``"parser"``) carrying
          the front-matter identity (type, confidence, scope, domain);
          scope is an identity constant, not derived state, so it is
          carried on the genesis event so ``_chain_scope()`` (api.py,
          mcp_server.py) can enforce the scope ACL from the chain
          alone, including after a state-file reload;
        * one lifecycle event for a non-provisional status (``VALIDATE``
          for ``validated``, ``DEPRECATE`` / ``FORK`` / ``ARCHIVE``
          likewise), acted by the last listed validator;
        * one event per L4 action block, typed by the block's action,
          carrying its actor, reasoning and ``{"action", "params"}``
          payload.  Blocks whose action has no ``EventType`` (or whose
          type needs EAL proof/payload fields a block cannot supply)
          are skipped rather than inventing an event type.

        The same chain object is returned on every access so transitions
        appended to it are visible to later readers.  A chain supplied
        explicitly at construction wins over this synthesis.
        """
        if self._event_chain is None:
            fm = self.front_matter
            chain = EventChain(concept_id=self.adl_id)
            chain.append(
                Event(
                    concept_id=self.adl_id,
                    event_type=EventType.SNAPSHOT,
                    actor="parser",
                    reasoning="genesis",
                    payload={
                        "synthetic": True,
                        "adl_type": fm.adl_type.value,
                        "confidence": fm.confidence,
                        "scope": fm.scope,
                        "domain": fm.domain,
                    },
                )
            )
            status_event_type = _STATUS_EVENT_TYPES.get(fm.status)
            if status_event_type is not None:
                chain.append(
                    Event(
                        concept_id=self.adl_id,
                        event_type=status_event_type,
                        actor=fm.validators[-1] if fm.validators else "system",
                        reasoning=f"Front-matter status: {fm.status.value}",
                        payload={"synthetic": True, "confidence": fm.confidence},
                    )
                )
            for block in self.action_blocks:
                try:
                    event_type = EventType(block.action)
                except ValueError:
                    continue
                if event_type in _EAL_EVENT_TYPES:
                    continue
                chain.append(
                    Event(
                        concept_id=self.adl_id,
                        event_type=event_type,
                        actor=block.actor or "system",
                        reasoning=block.reasoning,
                        timestamp=block.timestamp or datetime.now(timezone.utc).isoformat(),
                        payload={"action": block.action, "params": dict(block.params)},
                    )
                )
            self._event_chain = chain
        return self._event_chain

    def refresh_snapshot(self, chain: EventChain) -> None:
        """Sync the front matter (derived snapshot) FROM the chain."""
        self.front_matter.status = chain.status
        self.front_matter.confidence = chain.confidence
        self.front_matter.validators = chain.validators
        self.front_matter.updated_at = chain.updated_at

    def to_skeleton(self) -> ConceptSkeleton:
        return ConceptSkeleton(
            adl_id=self.adl_id,
            semantic_type=self.front_matter.adl_type,
            domain_tag=self.front_matter.domain,
            status=self.front_matter.status,
            scope=self.front_matter.scope,
            relation_summary=[
                f"{rel.source} {rel.relation} {rel.target}" for rel in self.relations
            ],
            evidence_count=len(self.evidence),
            confidence=self.front_matter.confidence,
            novelty=self.front_matter.novelty,
            tenant_id=getattr(self, "_tenant_id", None),
        )

    def validate_semantics(self) -> list[str]:
        """Run the semantic validator (front matter, body, relations)."""
        from .validator import ADLValidator

        return ADLValidator().validate_document(self)
