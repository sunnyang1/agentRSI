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

Authoritative commits go through `SqliteEventStore` (`db_path=` or
`ADLRSI_KERNEL_DB`) or `PostgresEventStore` (`postgres_url=` or
`ADLRSI_KERNEL_POSTGRES_URL`). The JSONL journal is an export / offline-audit
format only and is refused as a write store. With `ADLRSI_KERNEL_AUTHORITATIVE=1`
a missing store, keyring file or binding fails at startup, and plain
Python registries refuse to write.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, cast

from .agents.task import Task, TaskRegistry, TaskStatus, derive_task_status
from .exceptions import ADLConsensusError, GateViolationError
from .maat.anchor import AnchorSpec
from .maat.gates import HandoffContext, count_rework_loops, current_claim_holder
from .maat.governed import GovernedTaskRegistry
from .models import Event, EventChain, EventType

AUTHORITATIVE_ENV = "ADLRSI_KERNEL_AUTHORITATIVE"
DB_ENV = "ADLRSI_KERNEL_DB"
POSTGRES_URL_ENV = "ADLRSI_KERNEL_POSTGRES_URL"
KEYRING_ENV = "ADLRSI_KERNEL_KEYRING"
SIGNING_KEY_ENV = "ADLRSI_KERNEL_SIGNING_KEY"
# Legacy export-only variable; never accepted as an authoritative store.
JOURNAL_ENV = "ADLRSI_KERNEL_JOURNAL"
# Contract version exported by the compiled binding. A stale .pyd that lacks
# tenant-scoped storage/read methods or signing closure must fail at load
# time, not at commit.
EXPECTED_KERNEL_CONTRACT_VERSION = "adr-011-p2.0-migration-v8"

_ZERO_HASH = "0" * 64

_RUST_TO_PYTHON = {
    "task.created": EventType.TASK_CREATE,
    "task.assigned": EventType.TASK_ASSIGN,
    "task.claimed": EventType.TASK_CLAIM,
    "task.submitted": EventType.TASK_SUBMIT,
    "task.validated": EventType.TASK_VALIDATE,
    "task.closed": EventType.TASK_CLOSE,
    # Shared-resource transitions are committed events in the Rust stream.
    # The Python read-model has no dedicated type; they are projected as
    # message events so chain length/version stays aligned with Rust.
    "resource.claimed": EventType.MESSAGE,
    "resource.released": EventType.MESSAGE,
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

    def guarded_append(
        self: TaskRegistry, task_id: str, et: EventType, actor: str, payload: dict[str, Any]
    ) -> Event:
        if not isinstance(self, KernelAuthoritativeMixin):
            raise GateViolationError(
                "single_writer",
                "Python authoritative writes are closed; use kernel-backed registry",
            )
        return original_append(self, task_id, et, actor, payload)

    def guarded_create(self: TaskRegistry, *args: Any, **kwargs: Any):
        if not isinstance(self, KernelAuthoritativeMixin):
            raise GateViolationError(
                "single_writer",
                "Python authoritative writes are closed; use kernel-backed registry",
            )
        return original_create(self, *args, **kwargs)

    TaskRegistry._append = guarded_append  # type: ignore[method-assign]
    TaskRegistry.create_task = guarded_create  # type: ignore[method-assign]
    TaskRegistry._kernel_write_guard = True  # type: ignore[attr-defined]


def load_kernel():
    """Import the PyO3 extension; never fall back to Python decisions."""
    try:
        import agentrsi_py as kernel
    except ImportError as exc:  # pragma: no cover - environment failure
        raise RuntimeError(
            "authoritative Rust kernel is unavailable; refusing to write via Python"
        ) from exc
    contract = getattr(kernel, "KERNEL_CONTRACT_VERSION", None)
    if contract != EXPECTED_KERNEL_CONTRACT_VERSION:
        raise RuntimeError(
            "incompatible agentrsi_py binding: "
            f"contract {contract!r}, expected {EXPECTED_KERNEL_CONTRACT_VERSION!r}; "
            "rebuild the Rust extension (stale .pyd is refused)"
        )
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
    db_path: str | None = None
    # PostgreSQL authoritative store URL. Mutually exclusive with db_path.
    postgres_url: str | None = None
    keyring_path: str | None = None
    # Ed25519 writer identity (JSON with signer/key_version/private_key_hex).
    # Private keys never enter the event store; only signatures are persisted.
    signing_key_path: str | None = None
    # Export-only legacy parameter: passing it is a hard configuration error.
    journal_path: str | None = None
    # Optional external gate evidence (ADR-011 §6). Passed verbatim to Rust,
    # which validates schema_version and policy_revision == context.policy_ref.
    context_snapshot: dict[str, Any] | None = None
    kernel: Any = field(default_factory=load_kernel)
    session: Any = None
    receipts: list[dict[str, Any]] = field(default_factory=list)
    skipped: int = 0
    # Registry whose authoritative engine supplies evidence for the default
    # DecisionContextSnapshot (identity / lineage / capabilities / resources).
    registry: Any = field(default=None, repr=False, compare=False)
    # Task stream tenant observed at commit time (streams are tenant-scoped).
    _task_tenants: dict[str, str] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        production = kernel_enabled()
        if self.journal_path is not None or (production and os.environ.get(JOURNAL_ENV)):
            raise RuntimeError(
                "JSONL journal is export-only; authoritative commits require a SQLite db_path or PostgreSQL postgres_url"
            )
        db_path = self.db_path or os.environ.get(DB_ENV) or None
        postgres_url = self.postgres_url or os.environ.get(POSTGRES_URL_ENV) or None
        if db_path and postgres_url:
            raise RuntimeError(
                "pass exactly one authoritative store: db_path (SQLite) or postgres_url (PostgreSQL)"
            )
        keyring_path = self.keyring_path or os.environ.get(KEYRING_ENV) or None
        signing_key_path = self.signing_key_path or os.environ.get(SIGNING_KEY_ENV) or None
        if production:
            if not db_path and not postgres_url:
                raise RuntimeError(
                    f"{AUTHORITATIVE_ENV}=1 requires {DB_ENV} / explicit db_path or "
                    f"{POSTGRES_URL_ENV} / explicit postgres_url"
                )
            if not keyring_path:
                raise RuntimeError(
                    f"{AUTHORITATIVE_ENV}=1 requires {KEYRING_ENV} or explicit keyring_path"
                )
            if not os.path.isfile(keyring_path):
                raise RuntimeError(f"kernel keyring file not found: {keyring_path}")
            if not signing_key_path:
                raise RuntimeError(
                    f"{AUTHORITATIVE_ENV}=1 requires {SIGNING_KEY_ENV} or "
                    "explicit signing_key_path (unsigned production commits are refused)"
                )
            if not os.path.isfile(signing_key_path):
                raise RuntimeError(f"kernel signing key file not found: {signing_key_path}")
        if self.session is None:
            if postgres_url:
                self.session = self.kernel.KernelSession(
                    postgres_url=postgres_url,
                    keyring_path=keyring_path,
                    signing_key_path=signing_key_path,
                )
            elif db_path:
                self.session = self.kernel.KernelSession(
                    db_path=db_path,
                    keyring_path=keyring_path,
                    signing_key_path=signing_key_path,
                )
            else:
                self.session = self.kernel.KernelSession(
                    keyring_path=keyring_path,
                    signing_key_path=signing_key_path,
                )
        self.db_path = db_path
        self.postgres_url = postgres_url
        self.keyring_path = keyring_path
        self.signing_key_path = signing_key_path
        if production and not self.session.signing_enabled():
            raise RuntimeError(
                "authoritative kernel session has no signing identity; "
                "production commits must be signed"
            )

    def attach_registry(self, registry: Any) -> None:
        """Bind the registry providing immutable gate evidence for commits."""
        if self.registry is None:
            self.registry = registry

    def _registry_snapshot(self, command: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Build a DecisionContextSnapshot from the attached Python registry.

        The snapshot is evidence only: Rust validates its schema/policy
        revision and runs every gate itself. Without a registry (or an
        explicit snapshot) no evidence is supplied and Rust fails closed for
        any gate that needs it.
        """
        registry = self.registry
        if registry is None:
            return None
        from .agents.identity import AgentRegistry, AgentStatus, chain_kind

        engine = getattr(registry, "engine", None)
        if engine is None:
            return None
        known_capabilities: list[str] | None = None
        known_caps = getattr(registry, "known_capabilities", None)
        if callable(known_caps):
            known_capabilities = sorted(known_caps())
        known_parents: list[str] = []
        active_actors: list[str] = []
        agent_registry = getattr(registry, "agents", None)
        if agent_registry is None:
            agent_registry = AgentRegistry(engine)
        for concept_id, chain in engine.chains.items():
            kind = chain_kind(chain)
            if kind == "task":
                known_parents.append(concept_id)
            elif kind == "agent":
                if agent_registry.agent_status(concept_id) == AgentStatus.ACTIVE:
                    active_actors.append(concept_id)
        snapshot: dict[str, Any] = {
            "schema_version": int(getattr(self.kernel, "DECISION_CONTEXT_SCHEMA_VERSION", 1)),
            "policy_revision": _policy(self.anchor)["policy_ref"],
            "known_capabilities": known_capabilities,
            "known_parents": sorted(known_parents),
            "active_actors": sorted(active_actors),
        }
        resource_id = None
        if isinstance(command, dict):
            claim = command.get("Claim")
            if isinstance(claim, dict):
                resource = claim.get("resource")
                if isinstance(resource, dict):
                    candidate = resource.get("resource_id")
                    if isinstance(candidate, str) and candidate:
                        resource_id = candidate
        if resource_id and resource_id in self.anchor.shared_resources:
            states = json.loads(self.session.resource_states_json())
            current = next(
                (s for s in states if s.get("resource_id") == resource_id),
                None,
            )
            if current is None:
                current = {
                    "resource_id": resource_id,
                    "holder": None,
                    "task_id": None,
                    "version": 0,
                    "head_hash": _ZERO_HASH,
                    "contention_count": 0,
                }
            snapshot["resource_state"] = current
        return snapshot

    def _snapshot(self, command: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if self.context_snapshot is not None:
            snapshot = dict(self.context_snapshot)
            snapshot.setdefault(
                "schema_version",
                int(getattr(self.kernel, "DECISION_CONTEXT_SCHEMA_VERSION", 1)),
            )
            snapshot.setdefault("policy_revision", _policy(self.anchor)["policy_ref"])
            return snapshot
        return self._registry_snapshot(command)

    def _snapshot_json(self, command: dict[str, Any] | None = None) -> str | None:
        snapshot = self._snapshot(command)
        return None if snapshot is None else json.dumps(snapshot)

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
        snapshot_json = self._snapshot_json(command)
        if snapshot_json is None:
            raw = self.session.commit(
                task_id,
                json.dumps(command),
                json.dumps(context),
                json.dumps(_policy(self.anchor)),
            )
        else:
            raw = self.session.commit(
                task_id,
                json.dumps(command),
                json.dumps(context),
                json.dumps(_policy(self.anchor)),
                snapshot_json,
            )
        result = json.loads(raw)
        if result.get("outcome") != "accepted":
            raise GateViolationError(
                f"rust_kernel:{result.get('code', 'unknown')}",
                str(result.get("detail", "")),
            )
        self._task_tenants[task_id] = str(context.get("tenant") or "research")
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
        snapshot_json = self._snapshot_json(command)
        decide_args = [
            json.dumps(command),
            json.dumps(_state(task_id, chain_events)),
            json.dumps(_context(task_id, event.actor, event, chain_events, self.anchor)),
            json.dumps(_policy(self.anchor)),
        ]
        if snapshot_json is not None:
            decide_args.append(snapshot_json)
        result = json.loads(self.kernel.decide_json(*decide_args))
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

    def stream_events(self, task_id: str, tenant: str | None = None) -> list[dict[str, Any]]:
        resolved = tenant or self._task_tenants.get(task_id, "research")
        return cast(
            list[dict[str, Any]], json.loads(self.session.stream_events_json(task_id, resolved))
        )

    def state(self, task_id: str, tenant: str | None = None) -> dict[str, Any]:
        resolved = tenant or self._task_tenants.get(task_id, "research")
        return cast(dict[str, Any], json.loads(self.session.state_json(task_id, resolved)))

    def audit_records(self, tenant: str | None = None) -> list[dict[str, Any]]:
        if tenant is not None:
            return cast(
                list[dict[str, Any]], json.loads(self.session.audit_records_for_json(tenant))
            )
        return cast(list[dict[str, Any]], json.loads(self.session.audit_records_json()))

    def outbox(self, tenant: str | None = None) -> list[dict[str, Any]]:
        if tenant is not None:
            return cast(list[dict[str, Any]], json.loads(self.session.outbox_for_json(tenant)))
        return cast(list[dict[str, Any]], json.loads(self.session.outbox_json()))

    def rebuild_projection(self, task_id: str) -> EventChain:
        """Rebuild a Python EventChain from the Rust event store."""
        chain = EventChain(concept_id=task_id)
        for envelope in self.stream_events(task_id):
            _project_envelope(task_id, envelope, chain)
        return chain

    def verify_jsonl(
        self, path: str, options: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        resolved = dict(options or {})
        if kernel_enabled():
            mode = resolved.get("mode", "full")
            if mode != "full":
                raise RuntimeError(
                    "production verification requires mode=full; "
                    f"hash_only/legacy mode {mode!r} is refused"
                )
            if "keyring" not in resolved and "keyring_path" not in resolved:
                if self.keyring_path:
                    resolved["keyring_path"] = self.keyring_path
        return cast(
            list[dict[str, Any]],
            json.loads(self.kernel.verify_jsonl_binding(path, json.dumps(resolved))),
        )

    def legacy_hash(self, event: dict[str, Any]) -> str:
        return cast(str, self.kernel.legacy_hash_json(json.dumps(event)))


class KernelAuthoritativeMixin:
    """Fail-closed write path shared by both registry variants.

    Python only sends commands; Rust returns committed events, which are then
    projected into the Python chain for existing read-model consumers.
    """

    authority: KernelAuthority
    engine: Any

    def _init_authority(self, anchor: AnchorSpec | None = None) -> None:
        if getattr(self, "authority", None) is None:
            self.authority = KernelAuthority(anchor=anchor) if anchor else KernelAuthority()
        self.authority.attach_registry(self)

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
        self.authority = authority if authority is not None else KernelAuthority()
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
        if authority is None:
            initial_anchor = getattr(self, "anchor", None)
            authority = (
                KernelAuthority(anchor=initial_anchor) if initial_anchor else KernelAuthority()
            )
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
