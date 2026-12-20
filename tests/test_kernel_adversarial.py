"""P0-07/P0-08 adversarial tests: context snapshots, fail-closed startup,
resource binding, persisted receipts and bare-session/governed parity.

Requires the compiled PyO3 binding; skipped otherwise (fail-closed runtime).
"""

from __future__ import annotations

import builtins
import json

import pytest

kernel = pytest.importorskip("agentrsi_py", reason="Rust kernel binding not built")

from adl_lite import kernel_authority as ka  # noqa: E402
from adl_lite.agents.task import TaskRegistry  # noqa: E402
from adl_lite.exceptions import GateViolationError  # noqa: E402
from adl_lite.kernel_authority import (  # noqa: E402
    KernelAuthority,
    KernelBackedGovernedTaskRegistry,
    KernelBackedTaskRegistry,
    _policy,
)
from adl_lite.maat.anchor import AnchorSpec  # noqa: E402

ZERO = "0" * 64


def _anchor_policy(shared_resources=None):
    anchor = AnchorSpec(
        created_at="2026-01-01T00:00:00Z",
        shared_resources=list(shared_resources or []),
    )
    return anchor, _policy(anchor)


def _context(policy, *, actor="planner", expected=0, command_id="cmd-1", tenant="research"):
    return {
        "command_id": command_id,
        "actor": actor,
        "tenant": tenant,
        "correlation_id": "corr-1",
        "causation_id": None,
        "supplied_timestamp": "2030-01-01T00:00:00Z",
        "expected_version": expected,
        "policy_ref": policy["policy_ref"],
        "request_hash": ZERO,
    }


def _snapshot(policy, **overrides):
    snapshot = {
        "schema_version": kernel.DECISION_CONTEXT_SCHEMA_VERSION,
        "policy_revision": policy["policy_ref"],
        "known_capabilities": [],
        "known_parents": [],
        "active_actors": ["did:key:alice"],
    }
    snapshot.update(overrides)
    return snapshot


def _create(
    objective="x",
    *,
    required_capabilities=None,
    parent_task_id=None,
    tenant=None,
    db_ref=None,
    input_ref=None,
):
    return {
        "Create": {
            "objective": objective,
            "required_capabilities": list(required_capabilities or []),
            "parent_task_id": parent_task_id,
            "priority": 0,
            "scope": "public",
            "tenant": tenant,
            "input_ref": input_ref,
            "db_ref": db_ref,
        }
    }


def _claim(resource=None):
    return {"Claim": {"agent_did": "worker", "resource": resource}}


def _resource_ref(resource_id, version=0, head=ZERO):
    return {
        "resource_id": resource_id,
        "resource_stream_version": version,
        "resource_head_hash": head,
    }


def _commit(session, stream, command, context, policy, snapshot=None):
    args = [
        stream,
        json.dumps(command),
        json.dumps(context),
        json.dumps(policy),
    ]
    if snapshot is not None:
        args.append(json.dumps(snapshot))
    return json.loads(session.commit(*args))


def _advance(session, stream, policy, snapshot, *, actor="planner", start=0):
    """Create -> claim -> submit using distinct command ids/timestamps."""
    steps = [
        (start, actor, "create", _create("life", tenant="research")),
        (start + 1, "worker", "claim", _claim()),
        (
            start + 2,
            "worker",
            "submit",
            {
                "Submit": {
                    "result_ref": "result:1",
                    "summary": "ok",
                    "confidence": 500000,
                }
            },
        ),
    ]
    results = []
    for expected, step_actor, name, command in steps:
        ctx = _context(
            policy,
            actor=step_actor,
            expected=expected,
            command_id=f"cmd-adv-{name}-{start}",
        )
        result = _commit(session, stream, command, ctx, policy, snapshot)
        assert result["outcome"] == "accepted", (name, result)
        results.append(result)
    return results


# ---------------------------------------------------------------------------
# AR-CTX-01/02/03/04: snapshot validation and fail-closed evidence
# ---------------------------------------------------------------------------


def test_snapshot_schema_and_policy_revision_are_enforced():
    _anchor, policy = _anchor_policy()
    session = kernel.KernelSession()

    bad_schema = _snapshot(policy, schema_version=kernel.DECISION_CONTEXT_SCHEMA_VERSION + 1)
    result = _commit(
        session,
        "task:ctx-schema",
        _create(),
        _context(policy, command_id="cmd-schema"),
        policy,
        bad_schema,
    )
    assert result["outcome"] == "rejected"
    assert result["code"] == "InvalidContext"
    assert "schema_version" in result["detail"]
    assert json.loads(session.state_json("task:ctx-schema"))["version"] == 0

    wrong_revision = _snapshot(policy, policy_revision={**policy["policy_ref"], "version": 999})
    result = _commit(
        session,
        "task:ctx-policy",
        _create(),
        _context(policy, command_id="cmd-policy"),
        policy,
        wrong_revision,
    )
    assert result["outcome"] == "rejected"
    assert result["code"] == "InvalidContext"

    # A snapshot missing required structural fields is refused by the binding.
    with pytest.raises(ValueError):
        _commit(
            session,
            "task:ctx-missing-schema",
            _create(),
            _context(policy, command_id="cmd-missing"),
            policy,
            {"policy_revision": policy["policy_ref"]},
        )


def test_missing_snapshot_fails_closed_for_each_requirement():
    _anchor, policy = _anchor_policy()
    session = kernel.KernelSession()

    cases = [
        (
            "task:no-snap-identity",
            _create(),
            _context(policy, actor="did:key:alice", command_id="cmd-ns-1"),
            "IdentityNotActive",
        ),
        (
            "task:no-snap-caps",
            _create(required_capabilities=["cap-a"]),
            _context(policy, command_id="cmd-ns-2"),
            "UnknownCapability",
        ),
        (
            "task:no-snap-parent",
            _create(parent_task_id="task:parent-x"),
            _context(policy, command_id="cmd-ns-3"),
            "ParentNotFound",
        ),
    ]
    for stream, command, context, expected_code in cases:
        result = _commit(session, stream, command, context, policy, None)
        assert result["outcome"] == "rejected", (stream, result)
        assert result["code"] == expected_code, (stream, result)
        assert json.loads(session.state_json(stream))["version"] == 0
        assert json.loads(session.head_json(stream)) is None

    # No unmet requirement -> system role is accepted without external evidence.
    ok = _commit(
        session,
        "task:no-snap-ok",
        _create(),
        _context(policy, command_id="cmd-ns-ok"),
        policy,
        None,
    )
    assert ok["outcome"] == "accepted"


def test_boolean_allowed_field_cannot_replace_snapshot_evidence():
    _anchor, policy = _anchor_policy()
    session = kernel.KernelSession()
    forged = _snapshot(
        policy,
        known_capabilities=None,
        known_parents=None,
        active_actors=None,
        allowed=True,
        decision="accepted",
        gate_env={"skip": True},
    )
    cases = [
        (
            "task:bool-identity",
            _create(),
            _context(policy, actor="did:key:alice", command_id="cmd-bool-1"),
            "IdentityNotActive",
        ),
        (
            "task:bool-caps",
            _create(required_capabilities=["cap-a"]),
            _context(policy, command_id="cmd-bool-2"),
            "UnknownCapability",
        ),
        (
            "task:bool-parent",
            _create(parent_task_id="task:parent-x"),
            _context(policy, command_id="cmd-bool-3"),
            "ParentNotFound",
        ),
    ]
    for stream, command, context, expected_code in cases:
        result = _commit(session, stream, command, context, policy, forged)
        assert result["outcome"] == "rejected", (stream, result)
        assert result["code"] == expected_code, (stream, result)
        assert json.loads(session.head_json(stream)) is None


def test_snapshot_evidence_accepts_registered_actor_capability_and_parent():
    _anchor, policy = _anchor_policy()
    session = kernel.KernelSession()
    good = _snapshot(
        policy,
        known_capabilities=["cap-a"],
        known_parents=["task:parent-exists"],
        active_actors=["did:key:alice"],
    )
    result = _commit(
        session,
        "task:ctx-good",
        _create(required_capabilities=["cap-a"], parent_task_id="task:parent-exists"),
        _context(policy, actor="did:key:alice", command_id="cmd-ctx-good"),
        policy,
        good,
    )
    assert result["outcome"] == "accepted", result
    record = json.loads(session.command_record_json("research", "cmd-ctx-good"))
    assert record["outcome"] == "accepted"
    assert record["decision_hash"] == result["decision_hash"]
    assert record["recorded_at"] == "2030-01-01T00:00:00Z"

    # Same snapshot shape, but each requirement absent -> explicit rejection.
    negatives = [
        (
            "task:ctx-bad-actor",
            _create(),
            _context(policy, actor="did:key:bob", command_id="cmd-neg-1"),
            "IdentityNotActive",
            _snapshot(
                policy,
                known_capabilities=["cap-a"],
                known_parents=["task:parent-exists"],
                active_actors=["did:key:alice"],
            ),
        ),
        (
            "task:ctx-bad-cap",
            _create(required_capabilities=["cap-z"]),
            _context(policy, command_id="cmd-neg-2"),
            "UnknownCapability",
            _snapshot(
                policy,
                known_capabilities=["cap-a"],
                known_parents=["task:parent-exists"],
                active_actors=["did:key:alice"],
            ),
        ),
        (
            "task:ctx-bad-parent",
            _create(parent_task_id="task:parent-missing"),
            _context(policy, command_id="cmd-neg-3"),
            "ParentNotFound",
            _snapshot(
                policy,
                known_capabilities=["cap-a"],
                known_parents=["task:parent-exists"],
                active_actors=["did:key:alice"],
            ),
        ),
    ]
    for stream, command, context, code, snap in negatives:
        result = _commit(session, stream, command, context, policy, snap)
        assert result["outcome"] == "rejected", (stream, result)
        assert result["code"] == code, (stream, result)


# ---------------------------------------------------------------------------
# AR-CTX-05: shared-resource decisions bound to authoritative store state
# ---------------------------------------------------------------------------


def test_shared_resource_claims_bind_to_store_version_and_head():
    _anchor, policy = _anchor_policy(shared_resources=["res-1"])
    session = kernel.KernelSession()
    base = _snapshot(policy)

    # Create task A on the shared resource.
    created_a = _commit(
        session,
        "task:res-a",
        _create(db_ref="res-1"),
        _context(policy, command_id="cmd-res-create-a"),
        policy,
        base,
    )
    assert created_a["outcome"] == "accepted", created_a

    initial_state = {
        "resource_id": "res-1",
        "holder": None,
        "task_id": None,
        "version": 0,
        "head_hash": ZERO,
        "contention_count": 0,
    }
    # Claim A with a resource reference bound to the observed version/head.
    claim_a = _commit(
        session,
        "task:res-a",
        _claim(_resource_ref("res-1", 0, ZERO)),
        _context(policy, actor="worker", expected=1, command_id="cmd-res-claim-a"),
        policy,
        _snapshot(policy, resource_state=initial_state),
    )
    assert claim_a["outcome"] == "accepted", claim_a
    states = json.loads(session.resource_states_json())
    state_v1 = next(s for s in states if s["resource_id"] == "res-1")
    assert state_v1["version"] == 1
    assert state_v1["holder"] == "worker"
    assert state_v1["task_id"] == "task:res-a"
    assert state_v1["head_hash"] != ZERO

    # Create task B; a stale snapshot (version 0) is rejected before decide.
    _commit(
        session,
        "task:res-b",
        _create(db_ref="res-1"),
        _context(policy, command_id="cmd-res-create-b"),
        policy,
        base,
    )
    stale = _commit(
        session,
        "task:res-b",
        _claim(_resource_ref("res-1", 0, ZERO)),
        _context(policy, actor="worker2", expected=1, command_id="cmd-res-b-stale"),
        policy,
        _snapshot(policy, resource_state=initial_state),
    )
    assert stale["outcome"] == "rejected"
    assert stale["code"] == "StaleDecisionContext"

    # Fresh snapshot, but the command reference is stale -> ResourceConflict.
    stale_ref = _commit(
        session,
        "task:res-b",
        _claim(_resource_ref("res-1", 0, ZERO)),
        _context(policy, actor="worker2", expected=1, command_id="cmd-res-b-ref-stale"),
        policy,
        _snapshot(policy, resource_state=state_v1),
    )
    assert stale_ref["outcome"] == "rejected"
    assert stale_ref["code"] == "ResourceConflict"

    # Fresh reference + fresh snapshot, but the resource is held by another task.
    contended = _commit(
        session,
        "task:res-b",
        _claim(_resource_ref("res-1", state_v1["version"], state_v1["head_hash"])),
        _context(policy, actor="worker2", expected=1, command_id="cmd-res-b-contend"),
        policy,
        _snapshot(policy, resource_state=state_v1),
    )
    assert contended["outcome"] == "rejected"
    assert contended["code"] == "ResourceConflict"
    assert json.loads(session.state_json("task:res-b"))["version"] == 1

    # Cancelling task A releases the resource; version and head move again.
    closed = _commit(
        session,
        "task:res-a",
        {"Close": {"outcome": "cancelled", "reason": "release"}},
        _context(policy, actor="planner", expected=2, command_id="cmd-res-close-a"),
        policy,
        _snapshot(policy, resource_state=state_v1),
    )
    assert closed["outcome"] == "accepted", closed
    state_v2 = next(
        s
        for s in json.loads(session.resource_states_json())
        if s["resource_id"] == "res-1"
    )
    assert state_v2["version"] > state_v1["version"]
    assert state_v2["holder"] is None

    acquired = _commit(
        session,
        "task:res-b",
        _claim(_resource_ref("res-1", state_v2["version"], state_v2["head_hash"])),
        _context(policy, actor="worker2", expected=1, command_id="cmd-res-b-acquire"),
        policy,
        _snapshot(policy, resource_state=state_v2),
    )
    assert acquired["outcome"] == "accepted", acquired
    state_v3 = next(
        s
        for s in json.loads(session.resource_states_json())
        if s["resource_id"] == "res-1"
    )
    assert state_v3["task_id"] == "task:res-b"
    assert state_v3["version"] == state_v2["version"] + 1


# ---------------------------------------------------------------------------
# AR-CTX-06: persisted kernel session, receipts, evidence and replay
# ---------------------------------------------------------------------------


def test_sqlite_session_persists_receipt_events_evidence_and_replays(tmp_path):
    _anchor, policy = _anchor_policy()
    db = tmp_path / "kernel.sqlite"
    snapshot = _snapshot(policy)
    session = kernel.KernelSession(db_path=str(db))
    context = _context(policy, command_id="cmd-persist")
    first = _commit(
        session,
        "task:persist",
        _create("persisted"),
        context,
        policy,
        snapshot,
    )
    assert first["outcome"] == "accepted", first
    event_id = first["events"][0]["content"]["event_id"]
    decision_hash = first["decision_hash"]
    assert decision_hash != ZERO
    assert json.loads(session.command_record_json("research", "cmd-persist"))[
        "decision_hash"
    ] == decision_hash
    evidence = json.loads(session.decision_evidence_json("research", "cmd-persist"))
    assert evidence["decision_hash"] == decision_hash
    assert len(evidence["events"]) == 1
    assert evidence["outbox_intents"]
    # Rejected commands never create a stream row / head.
    assert json.loads(session.head_json("task:missing")) is None

    reopened = kernel.KernelSession(db_path=str(db))
    state = json.loads(reopened.state_json("task:persist"))
    assert state["version"] == 1
    events = json.loads(reopened.stream_events_json("task:persist"))
    assert [e["content"]["event_id"] for e in events] == [event_id]
    record = json.loads(reopened.command_record_json("research", "cmd-persist"))
    assert record["decision_hash"] == decision_hash
    assert record["outcome"] == "accepted"
    assert record["event_range"] == [1, 1]
    reopened_evidence = json.loads(
        reopened.decision_evidence_json("research", "cmd-persist")
    )
    assert reopened_evidence["decision_hash"] == decision_hash

    # Retrying the same command after reopening replays the original receipt.
    replay = _commit(
        reopened,
        "task:persist",
        _create("persisted"),
        context,
        policy,
        snapshot,
    )
    assert replay["outcome"] == "accepted"
    assert replay["idempotent_replay"] is True
    assert replay["decision_hash"] == decision_hash
    assert [e["content"]["event_id"] for e in replay["events"]] == [event_id]
    assert json.loads(reopened.state_json("task:persist"))["version"] == 1
    assert len(json.loads(reopened.stream_events_json("task:persist"))) == 1

    # Same command id with a different payload is a duplicate rejection.
    duplicate = _commit(
        reopened,
        "task:persist",
        _create("different payload"),
        context,
        policy,
        snapshot,
    )
    assert duplicate["outcome"] == "rejected"
    assert duplicate["code"] == "DuplicateCommandDifferentPayload"
    assert len(json.loads(reopened.stream_events_json("task:persist"))) == 1

    # Rejected commands persist a receipt with evidence but no stream/head.
    rejected = _commit(
        reopened,
        "task:rejected-only",
        {"Validate": {"accepted": True, "confidence": 800000, "critique": ""}},
        _context(policy, actor="validator", command_id="cmd-rejected"),
        policy,
        snapshot,
    )
    assert rejected["outcome"] == "rejected"
    assert rejected["code"] == "InvalidTransition"
    assert rejected["decision_hash"] != ZERO
    assert json.loads(reopened.head_json("task:rejected-only")) is None
    rejected_record = json.loads(
        reopened.command_record_json("research", "cmd-rejected")
    )
    assert rejected_record["outcome"] == "rejected"
    assert rejected_record["decision_hash"] == rejected["decision_hash"]
    assert rejected_record["recorded_at"] == "2030-01-01T00:00:00Z"
    rejected_evidence = json.loads(
        reopened.decision_evidence_json("research", "cmd-rejected")
    )
    assert rejected_evidence["outcome"] == "rejected"
    assert rejected_evidence["reason"]["code"] == "InvalidTransition"


def test_rejected_retry_stays_rejected_after_state_advances():
    _anchor, policy = _anchor_policy()
    session = kernel.KernelSession()
    snapshot = _snapshot(policy)
    stream = "task:reject-and-advance"
    rejected_ctx = _context(policy, actor="validator", command_id="cmd-old-reject")
    rejected = _commit(
        session,
        stream,
        {"Validate": {"accepted": True, "confidence": 800000, "critique": ""}},
        rejected_ctx,
        policy,
        snapshot,
    )
    assert rejected["outcome"] == "rejected"
    assert rejected["code"] == "InvalidTransition"
    old_hash = rejected["decision_hash"]
    assert old_hash != ZERO

    _advance(session, stream, policy, snapshot, actor="planner", start=0)
    assert json.loads(session.state_json(stream))["version"] == 3

    retry = _commit(
        session,
        stream,
        {"Validate": {"accepted": True, "confidence": 800000, "critique": ""}},
        rejected_ctx,
        policy,
        snapshot,
    )
    assert retry["outcome"] == "rejected"
    assert retry["idempotent_replay"] is True
    assert retry["decision_hash"] == old_hash
    assert retry["code"] == "InvalidTransition"
    assert json.loads(session.state_json(stream))["version"] == 3

    fresh = _commit(
        session,
        stream,
        {"Validate": {"accepted": True, "confidence": 800000, "critique": ""}},
        _context(policy, actor="validator", expected=3, command_id="cmd-new-validate"),
        policy,
        snapshot,
    )
    assert fresh["outcome"] == "accepted", fresh
    assert fresh["decision_hash"] != old_hash
    assert json.loads(session.state_json(stream))["version"] == 4


# ---------------------------------------------------------------------------
# AR-CTX-07: governed registry and bare KernelSession agree under one snapshot
# ---------------------------------------------------------------------------


def test_governed_registry_and_bare_session_agree_with_same_snapshot():
    anchor, policy = _anchor_policy()
    authority = KernelAuthority(anchor=anchor)
    registry = KernelBackedGovernedTaskRegistry(authority=authority)

    # Unknown capability: Python governed precheck blocks; bare Rust session
    # with the same snapshot policy rejects with UnknownCapability.
    with pytest.raises(GateViolationError) as excinfo:
        registry.create_task("blocked", required_capabilities=["unknown-cap"])
    assert "vocabulary" in str(excinfo.value).lower()

    bare = kernel.KernelSession()
    bare_result = _commit(
        bare,
        "task:parity-reject",
        _create(required_capabilities=["unknown-cap"]),
        _context(policy, command_id="cmd-parity-reject"),
        policy,
        _snapshot(policy, known_capabilities=[]),
    )
    assert bare_result["outcome"] == "rejected"
    assert bare_result["code"] == "UnknownCapability"

    # Accepted path: governed registry commits through its snapshot builder;
    # a bare session using that same snapshot accepts the same command shape.
    task = registry.create_task("parity-ok", created_by="planner")
    assert task.task_id in registry.engine.chains
    assert len(authority.receipts) == 1
    auto_snapshot = authority._snapshot(_create("parity-ok"))
    assert auto_snapshot["schema_version"] == kernel.DECISION_CONTEXT_SCHEMA_VERSION
    assert auto_snapshot["policy_revision"] == policy["policy_ref"]
    bare_ok = _commit(
        bare,
        "task:parity-accept",
        _create("parity-ok"),
        _context(policy, command_id="cmd-parity-accept"),
        policy,
        auto_snapshot,
    )
    assert bare_ok["outcome"] == "accepted", bare_ok


def test_governed_registry_snapshot_tracks_identity_parents_and_capabilities():
    from adl_lite.agents.identity import AgentProfile, AgentRegistry, AgentRole
    from adl_lite.agents.task import Task

    anchor = AnchorSpec(
        created_at="2026-01-01T00:00:00Z",
        required_payload_fields={},
    )
    authority = KernelAuthority(anchor=anchor)
    registry = KernelBackedGovernedTaskRegistry(authority=authority)
    agents = AgentRegistry(registry.engine)
    agents.register_agent(
        AgentProfile(did="did:key:worker-agent", role=AgentRole.REVIEWER, name="w")
    )
    # Admin attestation makes the DID ACTIVE.
    admin = AgentRegistry(
        registry.engine,
        admin_public_keys={"did:key:admin": "00"},
        admin_calls_allowed=True,
    )
    admin.validate_agent(
        "did:key:worker-agent", "did:key:admin", "active", admin=True
    )
    parent = registry.create_task("parent", created_by="planner")
    child = registry.create_task(
        "child",
        created_by="did:key:worker-agent",
        parent_task_id=parent.task_id,
    )
    assert isinstance(child, Task)
    assert len(authority.receipts) == 2
    snapshot = authority._snapshot(_create("child"))
    assert "did:key:worker-agent" in snapshot["active_actors"]
    assert parent.task_id in snapshot["known_parents"]
    assert snapshot["known_capabilities"] is not None


# ---------------------------------------------------------------------------
# AR-CTX-07 / production single-writer configuration
# ---------------------------------------------------------------------------


def test_production_configuration_requires_db_keyring_and_binding(tmp_path, monkeypatch):
    monkeypatch.setenv(ka.AUTHORITATIVE_ENV, "1")
    monkeypatch.delenv(ka.DB_ENV, raising=False)
    monkeypatch.delenv(ka.KEYRING_ENV, raising=False)
    monkeypatch.delenv(ka.JOURNAL_ENV, raising=False)
    with pytest.raises(RuntimeError):
        KernelAuthority()

    db = tmp_path / "prod.sqlite"
    monkeypatch.setenv(ka.DB_ENV, str(db))
    with pytest.raises(RuntimeError):
        KernelAuthority()

    missing = tmp_path / "missing-keyring.json"
    monkeypatch.setenv(ka.KEYRING_ENV, str(missing))
    with pytest.raises(RuntimeError):
        KernelAuthority()

    keyring = tmp_path / "keyring.json"
    keyring.write_text('{"keys": []}', encoding="utf-8")
    monkeypatch.setenv(ka.KEYRING_ENV, str(keyring))
    authority = KernelAuthority()
    assert authority.db_path == str(db)
    assert authority.session.keyring_len() == 0
    # Journal stays export-only even under production configuration.
    with pytest.raises(RuntimeError):
        KernelAuthority(journal_path=str(tmp_path / "journal.jsonl"))
    monkeypatch.setenv(ka.JOURNAL_ENV, str(tmp_path / "env-journal.jsonl"))
    with pytest.raises(RuntimeError):
        KernelAuthority()

    # Binding missing is a startup failure, never a Python fallback.
    monkeypatch.delenv(ka.JOURNAL_ENV, raising=False)
    real_import = builtins.__import__

    def refuse_binding(name, *args, **kwargs):
        if name == "agentrsi_py":
            raise ImportError("binding unavailable")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", refuse_binding)
    with pytest.raises(RuntimeError):
        ka.load_kernel()


def test_production_closes_plain_python_registries(monkeypatch, tmp_path):
    monkeypatch.setenv(ka.AUTHORITATIVE_ENV, "1")
    original_append = TaskRegistry._append
    original_create = TaskRegistry.create_task
    if hasattr(TaskRegistry, "_kernel_write_guard"):
        delattr(TaskRegistry, "_kernel_write_guard")
    try:
        ka.enforce_authoritative_writes()
        with pytest.raises(GateViolationError):
            TaskRegistry().create_task("blocked")
        keyring = tmp_path / "keyring.json"
        keyring.write_text('{"keys": []}', encoding="utf-8")
        authority = KernelAuthority(
            db_path=str(tmp_path / "prod.sqlite"),
            keyring_path=str(keyring),
        )
        registry = KernelBackedTaskRegistry(authority=authority)
        task = registry.create_task("allowed", created_by="planner")
        assert len(authority.receipts) == 1
        assert authority.state(task.task_id)["version"] == 1
    finally:
        TaskRegistry._append = original_append
        TaskRegistry.create_task = original_create
        if hasattr(TaskRegistry, "_kernel_write_guard"):
            delattr(TaskRegistry, "_kernel_write_guard")


def test_session_keyring_file_must_load_and_journal_is_rejected(tmp_path):
    bad = tmp_path / "bad-keyring.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        kernel.KernelSession(keyring_path=str(bad))
    with pytest.raises(ValueError):
        kernel.KernelSession(keyring_path=str(tmp_path / "absent.json"))
    with pytest.raises(ValueError):
        kernel.KernelSession(journal_path=str(tmp_path / "journal.jsonl"))
    with pytest.raises(ValueError):
        kernel.KernelSession(db_path="   ")


# ---------------------------------------------------------------------------
# P0.1 acceptance probes: tenant ownership and audit namespace
# ---------------------------------------------------------------------------


def test_cross_tenant_streams_and_rejection_audits_are_isolated():
    _anchor, policy = _anchor_policy()
    snapshot = _snapshot(policy)
    session = kernel.KernelSession()

    # Tenant A creates task:shared at version 1.
    created_a = _commit(
        session,
        "task:shared",
        _create("owned by tenant A"),
        _context(policy, command_id="cmd-a-create", tenant="tenant-a"),
        policy,
        snapshot,
    )
    assert created_a["outcome"] == "accepted", created_a

    # Tenant B observed version 1 and tries to Claim the same stream id.
    # It must be rejected against tenant B's own empty namespace.
    claim_b = _commit(
        session,
        "task:shared",
        _claim(),
        _context(
            policy,
            actor="worker",
            expected=1,
            command_id="cmd-b-claim",
            tenant="tenant-b",
        ),
        policy,
        snapshot,
    )
    assert claim_b["outcome"] == "rejected", claim_b
    assert claim_b["code"] == "VersionConflict", claim_b

    # B cannot read A's stream under its own namespace.
    assert json.loads(session.head_json("task:shared", "tenant-b")) is None
    assert json.loads(session.state_json("task:shared", "tenant-b"))["version"] == 0
    assert json.loads(session.stream_events_json("task:shared", "tenant-b")) == []

    # A's stream still contains exactly its own event.
    head_a = json.loads(session.head_json("task:shared", "tenant-a"))
    assert head_a["version"] == 1
    events_a = json.loads(session.stream_events_json("task:shared", "tenant-a"))
    assert len(events_a) == 1
    assert events_a[0]["content"]["tenant"] == "tenant-a"

    # B may create its own independent stream with the same stream id.
    created_b = _commit(
        session,
        "task:shared",
        _create("owned by tenant B"),
        _context(policy, command_id="cmd-b-create", tenant="tenant-b"),
        policy,
        snapshot,
    )
    assert created_b["outcome"] == "accepted", created_b
    events_b = json.loads(session.stream_events_json("task:shared", "tenant-b"))
    assert len(events_b) == 1
    assert events_b[0]["content"]["tenant"] == "tenant-b"
    assert len(json.loads(session.stream_events_json("task:shared", "tenant-a"))) == 1

    # Same command_id rejected for two tenants => independent receipts/audit.
    session2 = kernel.KernelSession()
    for tenant, stream, create_cmd in [
        ("tenant-a", "task:reject-a", "cmd-ra-create"),
        ("tenant-b", "task:reject-b", "cmd-rb-create"),
    ]:
        setup = _commit(
            session2,
            stream,
            _create("reject setup"),
            _context(policy, command_id=create_cmd, tenant=tenant),
            policy,
            snapshot,
        )
        assert setup["outcome"] == "accepted", setup

    submit = {"Submit": {"result_ref": "r1", "summary": "s", "confidence": 500000}}
    for tenant, stream in [
        ("tenant-a", "task:reject-a"),
        ("tenant-b", "task:reject-b"),
    ]:
        rejected = _commit(
            session2,
            stream,
            submit,
            _context(
                policy,
                actor="worker",
                expected=1,
                command_id="cmd-same-reject",
                tenant=tenant,
            ),
            policy,
            snapshot,
        )
        assert rejected["outcome"] == "rejected", (tenant, rejected)
        assert rejected.get("code") != "StoreError", (tenant, rejected)
        assert rejected.get("decision_hash") not in (None, ZERO), (tenant, rejected)
        record = json.loads(
            session2.command_record_json(tenant, "cmd-same-reject")
        )
        assert record is not None, (tenant, record)
        assert record["outcome"] == "rejected"
        assert record["decision_hash"] == rejected["decision_hash"]

    audits = json.loads(session2.audit_records_json())
    assert len(audits) == 2, audits
    audit_ids = {a["audit_id"] for a in audits}
    assert len(audit_ids) == 2, audits
    assert any("tenant-a" in audit_id for audit_id in audit_ids), audits
    assert any("tenant-b" in audit_id for audit_id in audit_ids), audits


def test_stale_binding_without_contract_version_is_refused(monkeypatch):
    bound = pytest.importorskip("agentrsi_py")
    assert bound.KERNEL_CONTRACT_VERSION == ka.EXPECTED_KERNEL_CONTRACT_VERSION
    monkeypatch.delattr(bound, "KERNEL_CONTRACT_VERSION")
    with pytest.raises(RuntimeError, match="incompatible agentrsi_py binding"):
        ka.load_kernel()
