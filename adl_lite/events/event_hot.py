from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import Enum
from typing import Any, NoReturn, SupportsIndex
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

CANON_VERSION = "1.0"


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

    def __ior__(self, value: object, /) -> NoReturn:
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

    def extend(self, values: object) -> NoReturn:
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

    __iadd__ = extend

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

    def model_post_init(self, __context: Any, /) -> None:
        if not self.hash:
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
