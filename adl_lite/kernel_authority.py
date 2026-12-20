"""Authoritative-write cutover to the Rust kernel (blueprint flow 13.2 / RG3).

After cutover the Rust kernel is the single writer of authoritative task
events: it folds its own event store into `TaskState`, runs `decide`, builds
the canonical V2 envelopes, and commits them atomically. Python never
constructs or decides an authoritative event. Its `EventChain` is a
projection of the envelopes returned by the Rust store.

There is no silent fallback: if the binding is unavailable, the kernel
rejects the command, or the projection does not match the committed envelope,
the write fails. Legacy read-only verification and experiment code can still
use the binding functions directly.

The Rust store is in-memory by default; set `ADLRSI_KERNEL_JOURNAL` (or pass
`journal_path=`) to persist committed append requests to an append-only JSONL
journal that is replayed into a fresh empty store on startup. A deployment
must enable `ADLRSI_KERNEL_AUTHORITATIVE=1` so plain Python registries refuse
to write at all.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .agents.task import Task, TaskRegistry, TaskStatus, derive_task_status
from .exceptions import ADLConsensusError, GateViolationError
from .maat.anchor import AnchorSpec
from .maat.gates import HandoffContext, count_rework_loops, current_claim_holder
from .maat.governed import GovernedTaskRegistry
from .models import Event, EventChain, EventType

AUTHORITATIVE_ENV = "ADLRSI_KERNEL_AUTHORITATIVE"
JOURNAL_ENV = "ADLRSI_KERNEL_JOURNAL"

_ZERO_HASH = "0" * 64

_RUST_TO_PYTHON = {
    "task.created": EventType.TASK_CREATE,
    "task.assigned": EventType.TASK_ASSIGN,
    "task.claimed": EventType.TASK_CLAIM,
    "task.submitted": EventType.TASK_SUBMIT,
    "task.validated": EventType.TASK_VALIDATE,
    "task.closed": EventType.TASK_CLOSE,
}


def kernel_enabled() -> bool:
    """Deployment switch. Production must set this to a truthy value."""
    return os.environ.get(AUTHORITATIVE_ENV, "0").strip().lower() in {"1", "true", "yes", "on"}


def enforce_authoritative_writes() -> None:
    """Deployment switch: close the Python authoritative write path.

    When `ADLRSI_KERNEL_AUTHORITATIVE=1`, plain `TaskRegistry` /
    `GovernedTaskRegistry` instances refuse to write; only kernel-backed
    registries are allowed. This enforces the single-writer rule instead of
    relying on callers to choose the right class.
    """
    if not kernel_enabled():
        return
    if getattr(TaskRegistry, "_kernel_write_guard", False):
        return

    original_append = TaskRegistry._append
    original_create = TaskRegistry.create_task

    def guarded_append(self, task_id, et, actor, payload):
        if not isinstance(self, KernelAuthoritativeMixin):
            raise GateViolationError(
                "single_writer",
                "Python authoritative writes are closed; use kernel-backed registry",
            )
        return original_append(self, task_id, et, actor, payload)

    def guarded_create(self, *args, **kwargs):
        if not isinstance(self, KernelAuthoritativeMixin):
            raise GateViolationError(
                "single_writer",
                "Python authoritative writes are closed; use kernel-backed registry",
            )
        return original_create(self, *args, **kwargs)

    TaskRegistry._append = guarded_append
    TaskRegistry.create_task = guarded_create
    TaskRegistry._kernel_write_guard = True


def load_kernel():
    """Import the PyO3 extension; never fall back to Python decisions."""
    try:
        import agentrsi_py as kernel
    except ImportError as exc:  # pragma: no cover - environment failure
        raise RuntimeError(
            "authoritative Rust kernel is unavailable; refusing to write via Python"
        ) from exc
    return kernel


def _policy(anchor: AnchorSpec) -> dict[str, Any]:
    rules = anchor.content_dict()
    rules["version"] = anchor.version
    return {
        "policy_ref": {
            "policy_id": anchor.anchor_id,
            "version": anchor.version,
            "content_hash": anchor.anchor_hash(),
            "ruleset_hash": _ZERO_HASH,
        },
        "rules": rules,
    }


def _state(task_id: str, events: list[Event]) -> dict[str, Any]:
    """Derive Rust TaskState from the Python projection (shadow/read-only)."""
    status = derive_task_status(events).value
    genesis = events[0].payload if events else {}
    validators: list[str] = []
    result_ref: str | None = None
    for event in events:
        if event.event_type == EventType.TASK_SUBMIT:
            result_ref = event.payload.get("result_ref")
        if event.event_type == EventType.TASK_VALIDATE and event.actor not in validators:
            validators.append(event.actor)
    return {
        "stream_id": task_id,
        "status": status,
        "version": len(events),
        "head_hash": events[-1].hash if events else _ZERO_HASH,
        "rework_loops": count_rework_loops(list(events)),
        "holder": current_claim_holder(events),
        "result_ref": result_ref,
        "validators": validators,
        "objective": genesis.get("objective", ""),
        "required_capabilities": genesis.get("required_capabilities", []),
        "parent_task_id": genesis.get("parent_task_id"),
        "priority": genesis.get("priority", 0),
        "scope": genesis.get("scope", "public"),
        "tenant": genesis.get("tenant"),
        "input_ref": genesis.get("input_ref"),
        "db_ref": genesis.get("db_ref"),
        "closed": status == "closed",
    }


def _context(
    task_id: str, actor: str, event: Event, events: list[Event], anchor: AnchorSpec
) -> dict[str, Any]:
    return {
        "command_id": f"cmd-{event.event_id}",
        "actor": actor,
        "tenant": (events[0].payload.get("tenant") if events else None) or "research",
        "correlation_id": task_id,
        "causation_id": None,
        "supplied_timestamp": event.timestamp,
        "expected_version": len(events),
        "policy_ref": _policy(anchor)["policy_ref"],
        "request_hash": event.hash or _ZERO_HASH,
    }


def _command(event_type: EventType, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Map a task event to the Rust TaskCommand wire format."""
    et = event_type.value if isinstance(event_type, EventType) else str(event_type)
    if et == EventType.TASK_CREATE.value:
        return {
            "Create": {
                "objective": payload.get("objective", ""),
                "required_capabilities": payload.get("required_capabilities", []),
                "parent_task_id": payload.get("parent_task_id"),
                "priority": payload.get("priority", 0),
                "scope": payload.get("scope", "public"),
                "tenant": payload.get("tenant"),
                "input_ref": payload.get("input_ref"),
                "db_ref": payload.get("db_ref"),
            }
        }
    if et == EventType.TASK_ASSIGN.value:
        return {"Assign": {"agent_did": payload.get("agent_did", "")}}
    if et == EventType.TASK_CLAIM.value:
        return {
            "Claim": {
                "agent_did": payload.get("agent_did", ""),
                "resource": payload.get("resource"),
            }
        }
    if et == EventType.TASK_SUBMIT.value:
        return {
            "Submit": {
                "result_ref": payload.get("result_ref", ""),
                "summary": payload.get("summary", ""),
                "confidence": int(round(float(payload.get("confidence", 0.5)) * 1_000_000)),
            }
        }
    if et == EventType.TASK_VALIDATE.value:
        return {
            "Validate": {
                "accepted": bool(payload.get("accepted", False)),
                "confidence": int(round(float(payload.get("confidence", 0.8)) * 1_000_000)),
                "critique": payload.get("critique", ""),
            }
        }
    if et == EventType.TASK_CLOSE.value:
        return {
            "Close": {
                "outcome": payload.get("outcome", ""),
                "reason": payload.get("reason", ""),
            }
        }
    return None


def _project_envelope(task_id: str, envelope: dict[str, Any], chain: EventChain) -> Event:
    """Project a Rust-committed envelope into the Python read-model chain.

    The event_id, timestamp, actor and payload are the ones the Rust kernel
    committed. The Python chain still computes its local legacy hash so that
    existing read-model tooling keeps working; that hash is a projection
    detail, never an authority.
    """
    content = envelope["content"]
    rust_type = content["event_type"]
    try:
        py_type = _RUST_TO_PYTHON[rust_type]
    except KeyError as exc:  # pragma: no cover - contract violation
        raise GateViolationError(
            "rust_kernel:unknown_event", f"unexpected event type {rust_type}"
        ) from exc
    payload = dict(content["payload"])
    payload.pop("type", None)
    if rust_type in {"task.submitted", "task.validated"} and isinstance(
        payload.get("confidence"), int
    ):
        payload["confidence"] = payload["confidence"] / 1_000_000
    expected_prev = chain.events[-1].event_id if chain.events else None
    if content.get("previous_event_id") != expected_prev:
        raise GateViolationError(
            "rust_kernel:projection_mismatch",
            f"previous_event_id {content.get('previous_event_id')} != projection {expected_prev}",
        )
    if content["stream_id"] != task_id:
        raise GateViolationError("rust_kernel:projection_mismatch", "stream id mismatch")
    event = Event(
        event_id=content["event_id"],
        concept_id=task_id,
        event_type=py_type,
        actor=content["actor"],
        timestamp=content["recorded_at"],
        payload=payload,
    )
    chain.append(event)
    return event


@dataclass
class KernelAuthority:
    """Fail-closed adapter: Rust decides, creates and stores authoritative events."""

    anchor: AnchorSpec = field(default_factory=AnchorSpec)
    journal_path: str | None = None
    kernel: Any = field(default_factory=load_kernel)
    session: Any = None
    receipts: list[dict[str, Any]] = field(default_factory=list)
    skipped: int = 0

    def __post_init__(self) -> None:
        if self.session is None:
            path = self.journal_path or os.environ.get(JOURNAL_ENV) or None
            self.session = self.kernel.KernelSession(journal_path=path)

    def _command_context(self, task_id: str, actor: str, events: list[Event]) -> dict[str, Any]:
        genesis = events[0].payload if events else {}
        return {
            "command_id": f"cmd-{uuid.uuid4().hex}",
            "actor": actor,
            "tenant": genesis.get("tenant") or "research",
            "correlation_id": task_id,
            "causation_id": None,
            "supplied_timestamp": datetime.now(timezone.utc).isoformat(),
            "expected_version": len(events),
            "policy_ref": _policy(self.anchor)["policy_ref"],
            "request_hash": _ZERO_HASH,
        }

    def commit(
        self,
        task_id: str,
        event_type: EventType,
        actor: str,
        payload: dict[str, Any],
        chain: EventChain,
    ) -> list[Event]:
        """Submit one command to the Rust kernel and project the committed events."""
        command = _command(event_type, payload)
        if command is None:
            raise GateViolationError(
                "rust_kernel:unsupported_event",
                f"{getattr(event_type, 'value', event_type)} is not an authoritative task command",
            )
        events = chain.events
        context = self._command_context(task_id, actor, events)
        raw = self.session.commit(
            task_id,
            json.dumps(command),
            json.dumps(context),
            json.dumps(_policy(self.anchor)),
        )
        result = json.loads(raw)
        if result.get("outcome") != "accepted":
            raise GateViolationError(
                f"rust_kernel:{result.get('code', 'unknown')}",
                str(result.get("detail", "")),
            )
        projected: list[Event] = []
        for envelope in result.get("events", []):
            projected.append(_project_envelope(task_id, envelope, chain))
            content = envelope["content"]
            self.receipts.append(
                {
                    "event_id": content["event_id"],
                    "event_type": getattr(event_type, "value", str(event_type)),
                    "decision_hash": result.get("decision_hash"),
                    "expected_version": context["expected_version"],
                    "stream_version": content["stream_version"],
                    "event_hash": envelope["hash"],
                    "idempotent_replay": bool(result.get("idempotent_replay", False)),
                }
            )
        if not projected and not result.get("idempotent_replay"):
            raise GateViolationError("rust_kernel:no_event", "accepted command produced no events")
        return projected

    # -- read-only shadow helpers -----------------------------------------

    def authorize(
        self, task_id: str, event: Event, chain_events: list[Event]
    ) -> dict[str, Any] | None:
        """Legacy read-only decision probe used by differential tests only."""
        command = _command(event.event_type, event.payload)
        if command is None:
            self.skipped += 1
            return None
        result = json.loads(
            self.kernel.decide_json(
                json.dumps(command),
                json.dumps(_state(task_id, chain_events)),
                json.dumps(_context(task_id, event.actor, event, chain_events, self.anchor)),
                json.dumps(_policy(self.anchor)),
            )
        )
        if result.get("outcome") != "accepted":
            raise GateViolationError(
                f"rust_kernel:{result.get('code', 'unknown')}",
                str(result.get("detail", "")),
            )
        receipt = {
            "event_id": event.event_id,
            "event_type": event.event_type.value,
            "decision_hash": result["decision_hash"],
            "expected_version": result["expected_version"],
        }
        self.receipts.append(receipt)
        return receipt

    def stream_events(self, task_id: str) -> list[dict[str, Any]]:
        return json.loads(self.session.stream_events_json(task_id))

    def state(self, task_id: str) -> dict[str, Any]:
        return json.loads(self.session.state_json(task_id))

    def audit_records(self) -> list[dict[str, Any]]:
        return json.loads(self.session.audit_records_json())

    def outbox(self) -> list[dict[str, Any]]:
        return json.loads(self.session.outbox_json())

    def rebuild_projection(self, task_id: str) -> EventChain:
        """Rebuild a Python EventChain from the Rust event store."""
        chain = EventChain(concept_id=task_id)
        for envelope in self.stream_events(task_id):
            _project_envelope(task_id, envelope, chain)
        return chain

    def verify_jsonl(
        self, path: str, options: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return json.loads(self.kernel.verify_jsonl_binding(path, json.dumps(options or {})))

    def legacy_hash(self, event: dict[str, Any]) -> str:
        return self.kernel.legacy_hash_json(json.dumps(event))


class KernelAuthoritativeMixin:
    """Fail-closed write path shared by both registry variants.

    Python only sends commands; Rust returns committed events, which are then
    projected into the Python chain for existing read-model consumers.
    """

    authority: KernelAuthority

    def _init_authority(self, anchor: AnchorSpec | None = None) -> None:
        if getattr(self, "authority", None) is None:
            self.authority = KernelAuthority(anchor=anchor) if anchor else KernelAuthority()

    def create_task(
        self,
        objective: str,
        required_capabilities: list[str] | None = None,
        created_by: str = "planner",
        parent_task_id: str | None = None,
        priority: int = 0,
        scope: str = "public",
        tenant: str | None = None,
        input_ref: str | None = None,
        db_ref: str | None = None,
    ) -> Task:
        self._init_authority(getattr(self, "anchor", None))
        task_id = f"task:{uuid.uuid4().hex}"
        payload = {
            "objective": objective,
            "required_capabilities": required_capabilities or [],
            "parent_task_id": parent_task_id,
            "priority": priority,
            "scope": scope,
            "tenant": tenant,
            "input_ref": input_ref,
            "db_ref": db_ref,
        }
        chain = EventChain(concept_id=task_id)
        self.authority.commit(task_id, EventType.TASK_CREATE, created_by, payload, chain)
        self.engine.chains[task_id] = chain
        return Task(
            task_id=task_id,
            objective=objective,
            required_capabilities=required_capabilities or [],
            parent_task_id=parent_task_id,
            priority=priority,
            scope=scope,
            tenant=tenant,
        )

    def _append(self, task_id: str, et: EventType, actor: str, payload: dict[str, Any]) -> Event:
        self._init_authority(getattr(self, "anchor", None))
        chain = self.engine.chains.get(task_id)
        if chain is None:
            raise ADLConsensusError(f"unknown task: {task_id}")
        events = self.authority.commit(task_id, et, actor, payload, chain)
        return events[-1]


class KernelBackedTaskRegistry(KernelAuthoritativeMixin, TaskRegistry):
    """TaskRegistry whose authoritative writes go through the Rust kernel."""

    def __init__(self, *args: Any, authority: KernelAuthority | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.authority = authority
        self._init_authority()


class KernelBackedGovernedTaskRegistry(KernelAuthoritativeMixin, GovernedTaskRegistry):
    """Governed registry variant that commits through the Rust kernel.

    Python gate-audit MESSAGE events are disabled here: Rust commits its own
    decision audit records, and accepting Python-only chain appends would
    break the single-writer rule.
    """

    def __init__(self, *args: Any, authority: KernelAuthority | None = None, **kwargs: Any) -> None:
        kwargs["audit_gates"] = False
        super().__init__(*args, **kwargs)
        self.authority = authority
        self._init_authority(getattr(self, "anchor", None))
        # One governing contract: the Python projection gates and the Rust
        # kernel must see the same anchor, or they can silently disagree.
        anchor = getattr(self.authority, "anchor", None)
        if anchor is not None and anchor is not self.anchor:
            self.anchor = anchor
            self.locks = self.locks.__class__(set(anchor.shared_resources))
            self.gates = self.gates.__class__(anchor, self.locks, self.agents)

    def create_task(
        self,
        objective: str,
        required_capabilities: list[str] | None = None,
        created_by: str = "planner",
        parent_task_id: str | None = None,
        priority: int = 0,
        scope: str = "public",
        tenant: str | None = None,
        input_ref: str | None = None,
        db_ref: str | None = None,
    ) -> Task:
        probe = HandoffContext(
            task_id="<new>",
            event_type=EventType.TASK_CREATE,
            actor=created_by,
            payload={
                "required_capabilities": required_capabilities or [],
                "parent_task_id": parent_task_id,
                "db_ref": db_ref,
            },
            current_status=TaskStatus.OPEN,
        )
        self._check(probe)
        return KernelAuthoritativeMixin.create_task(
            self,
            objective,
            required_capabilities=required_capabilities,
            created_by=created_by,
            parent_task_id=parent_task_id,
            priority=priority,
            scope=scope,
            tenant=tenant,
            input_ref=input_ref,
            db_ref=db_ref,
        )
