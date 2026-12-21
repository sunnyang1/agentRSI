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
WRITER_SIGNER = "did:key:runbook-writer"
WRITER_KEY_VERSION = 1
WRITER_SEED_HEX = "57" * 32
WRITER_PUBLIC_HEX = "c84069fa2216c6edc1d52ca83aa11c267dd5440afa526090ca43ebd0ca86a9cf"
SNAPSHOT_PUBLIC_HEX = "dac31ebca159d283f8341fd90d7fa1cd95bf5eccab657f7952662e67e56afbe3"


def _write_signing_key(tmp_path, name="signing-key.json"):
    path = tmp_path / name
    path.write_text(
        json.dumps(
            {
                "signer": WRITER_SIGNER,
                "key_version": WRITER_KEY_VERSION,
                "private_key_hex": WRITER_SEED_HEX,
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_writer_keyring(tmp_path, name="kernel-keyring.json"):
    path = tmp_path / name
    path.write_text(
        json.dumps(
            {
                "keys": [
                    {
                        "signer": WRITER_SIGNER,
                        "key_version": WRITER_KEY_VERSION,
                        "public_key": WRITER_PUBLIC_HEX,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return path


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
    assert [e["content"]["event_type"] for e in claim_a["events"]] == [
        "resource.claimed",
        "task.claimed",
    ]
    assert claim_a["events"][1]["content"]["stream_version"] == 3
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
        _context(policy, actor="planner", expected=3, command_id="cmd-res-close-a"),
        policy,
        _snapshot(policy, resource_state=state_v1),
    )
    assert closed["outcome"] == "accepted", closed
    assert [e["content"]["event_type"] for e in closed["events"]] == [
        "resource.released",
        "task.closed",
    ]
    assert json.loads(session.state_json("task:res-a"))["version"] == 5
    state_v2 = next(
        s for s in json.loads(session.resource_states_json()) if s["resource_id"] == "res-1"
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
        s for s in json.loads(session.resource_states_json()) if s["resource_id"] == "res-1"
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
    assert (
        json.loads(session.command_record_json("research", "cmd-persist"))["decision_hash"]
        == decision_hash
    )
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
    reopened_evidence = json.loads(reopened.decision_evidence_json("research", "cmd-persist"))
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
    rejected_record = json.loads(reopened.command_record_json("research", "cmd-rejected"))
    assert rejected_record["outcome"] == "rejected"
    assert rejected_record["decision_hash"] == rejected["decision_hash"]
    assert rejected_record["recorded_at"] == "2030-01-01T00:00:00Z"
    rejected_evidence = json.loads(reopened.decision_evidence_json("research", "cmd-rejected"))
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
    admin.validate_agent("did:key:worker-agent", "did:key:admin", "active", admin=True)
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
    monkeypatch.delenv(ka.POSTGRES_URL_ENV, raising=False)
    monkeypatch.delenv(ka.KEYRING_ENV, raising=False)
    monkeypatch.delenv(ka.SIGNING_KEY_ENV, raising=False)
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

    keyring = _write_writer_keyring(tmp_path)
    monkeypatch.setenv(ka.KEYRING_ENV, str(keyring))
    # Keyring alone is not enough: production commits must be signed.
    with pytest.raises(RuntimeError):
        KernelAuthority()
    missing_signing = tmp_path / "missing-signing.json"
    monkeypatch.setenv(ka.SIGNING_KEY_ENV, str(missing_signing))
    with pytest.raises(RuntimeError):
        KernelAuthority()
    signing_key = _write_signing_key(tmp_path)
    monkeypatch.setenv(ka.SIGNING_KEY_ENV, str(signing_key))
    authority = KernelAuthority()
    assert authority.db_path == str(db)
    assert authority.signing_key_path == str(signing_key)
    assert authority.session.signing_enabled() is True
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
        keyring = _write_writer_keyring(tmp_path)
        signing_key = _write_signing_key(tmp_path)
        authority = KernelAuthority(
            db_path=str(tmp_path / "prod.sqlite"),
            keyring_path=str(keyring),
            signing_key_path=str(signing_key),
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


def test_postgres_url_configuration_is_exclusive_and_checked_in_production(tmp_path, monkeypatch):
    monkeypatch.delenv(ka.DB_ENV, raising=False)
    monkeypatch.setenv(ka.POSTGRES_URL_ENV, "postgresql://postgres@127.0.0.1:1/postgres")
    with pytest.raises(RuntimeError, match="exactly one authoritative store"):
        KernelAuthority(db_path=str(tmp_path / "both.sqlite"))
    monkeypatch.setenv(ka.AUTHORITATIVE_ENV, "1")
    with pytest.raises(RuntimeError, match="requires"):
        KernelAuthority()
    with pytest.raises(ValueError, match="exactly one authoritative store"):
        kernel.KernelSession(
            db_path=":memory:", postgres_url="postgresql://postgres@127.0.0.1:1/postgres"
        )
    with pytest.raises(ValueError, match="postgres_url must not be empty"):
        kernel.KernelSession(postgres_url="   ")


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

    # Outbox rows carry tenant identity and the lease/ack API is tenant-scoped.
    outbox_a = json.loads(session.outbox_for_json("tenant-a"))
    outbox_b = json.loads(session.outbox_for_json("tenant-b"))
    assert len(outbox_a) == 1 and outbox_a[0]["tenant"] == "tenant-a", outbox_a
    assert len(outbox_b) == 1 and outbox_b[0]["tenant"] == "tenant-b", outbox_b
    claimed_a = json.loads(
        session.claim_outbox_json(
            "tenant-a", "py-consumer", 1, "2030-01-01T00:00:02Z", "2030-01-01T00:05:00Z"
        )
    )
    assert len(claimed_a) == 1 and claimed_a[0]["tenant"] == "tenant-a", claimed_a
    assert session.ack_outbox(
        "tenant-a", claimed_a[0]["message_id"], "py-consumer", "2030-01-01T00:00:03Z"
    )
    assert (
        json.loads(
            session.claim_outbox_json(
                "tenant-a", "other", 1, "2030-01-01T00:00:04Z", "2030-01-01T00:05:00Z"
            )
        )
        == []
    )
    claimed_b = json.loads(
        session.claim_outbox_json(
            "tenant-b", "py-consumer", 1, "2030-01-01T00:00:02Z", "2030-01-01T00:05:00Z"
        )
    )
    assert len(claimed_b) == 1 and claimed_b[0]["tenant"] == "tenant-b", claimed_b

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
        record = json.loads(session2.command_record_json(tenant, "cmd-same-reject"))
        assert record is not None, (tenant, record)
        assert record["outcome"] == "rejected"
        assert record["decision_hash"] == rejected["decision_hash"]

    audits = json.loads(session2.audit_records_json())
    assert len(audits) == 2, audits
    audit_ids = {a["audit_id"] for a in audits}
    assert len(audit_ids) == 2, audits
    assert any("tenant-a" in audit_id for audit_id in audit_ids), audits
    assert any("tenant-b" in audit_id for audit_id in audit_ids), audits
    for tenant in ("tenant-a", "tenant-b"):
        scoped = json.loads(session2.audit_records_for_json(tenant))
        assert len(scoped) == 1, (tenant, scoped)
        assert tenant in scoped[0]["audit_id"], (tenant, scoped)


def test_stale_binding_without_contract_version_is_refused(monkeypatch):
    bound = pytest.importorskip("agentrsi_py")
    assert bound.KERNEL_CONTRACT_VERSION == ka.EXPECTED_KERNEL_CONTRACT_VERSION
    assert callable(bound.migrate_sqlite_to_postgres_json)
    monkeypatch.delattr(bound, "KERNEL_CONTRACT_VERSION")
    with pytest.raises(RuntimeError, match="incompatible agentrsi_py binding"):
        ka.load_kernel()


# ---------------------------------------------------------------------------
# P1.1 / P1.2 acceptance probes: signed evidence, production gate, read faults
# ---------------------------------------------------------------------------


def test_p1_signed_commits_full_verify_and_keyring_binding(tmp_path):
    _anchor, policy = _anchor_policy()
    keyring = _write_writer_keyring(tmp_path)
    signing_key = _write_signing_key(tmp_path)
    db = tmp_path / "signed.sqlite"
    session = kernel.KernelSession(
        db_path=str(db),
        keyring_path=str(keyring),
        signing_key_path=str(signing_key),
    )
    assert session.signing_enabled() is True
    result = _commit(
        session,
        "task:p1-signed",
        _create("signed"),
        _context(policy, command_id="cmd-p1-signed-0"),
        policy,
        _snapshot(policy),
    )
    assert result["outcome"] == "accepted", result
    events = json.loads(session.stream_events_json("task:p1-signed"))
    assert len(events) == 1 and len(events[0]["signatures"]) == 1
    assert events[0]["signatures"][0]["signer"] == WRITER_SIGNER
    assert events[0]["signatures"][0]["key_version"] == WRITER_KEY_VERSION

    stream_file = tmp_path / "signed_stream.jsonl"
    stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    full = json.loads(
        kernel.verify_jsonl_binding(
            str(stream_file),
            json.dumps({"policy": policy, "keyring_path": str(keyring), "mode": "full"}),
        )
    )
    assert [r["status"] for r in full] == ["pass"]
    assert full[0]["mode"] == "full"
    assert full[0]["signature_summary"]["verified"] == 1
    assert full[0]["signature_summary"]["unsigned"] == 0
    assert full[0]["policy_summary"]["missing_policy"] == 0

    missing_key = json.loads(
        kernel.verify_jsonl_binding(str(stream_file), json.dumps({"policy": policy}))
    )
    assert [r["status"] for r in missing_key] == ["missing_evidence"]
    assert missing_key[0]["signature_summary"]["missing_key"] == 1
    legacy = json.loads(
        kernel.verify_jsonl_binding(
            str(stream_file), json.dumps({"policy": policy, "mode": "hash_only"})
        )
    )
    assert [r["status"] for r in legacy] == ["pass"]
    assert legacy[0]["mode"] == "hash_only"

    # Keyring must register the exact signing key (no silent mismatch).
    wrong_keyring = tmp_path / "wrong-keyring.json"
    wrong_keyring.write_text(
        json.dumps(
            {
                "keys": [
                    {
                        "signer": WRITER_SIGNER,
                        "key_version": 1,
                        "public_key": SNAPSHOT_PUBLIC_HEX,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        kernel.KernelSession(keyring_path=str(wrong_keyring), signing_key_path=str(signing_key))
    empty_keyring = tmp_path / "empty-keyring.json"
    empty_keyring.write_text('{"keys": []}', encoding="utf-8")
    with pytest.raises(ValueError):
        kernel.KernelSession(keyring_path=str(empty_keyring), signing_key_path=str(signing_key))

    # Bad signing key files fail closed at startup.
    for name, payload in [
        (
            "bad-seed.json",
            {"signer": WRITER_SIGNER, "key_version": 1, "private_key_hex": "11"},
        ),
        (
            "zero-version.json",
            {"signer": WRITER_SIGNER, "key_version": 0, "private_key_hex": WRITER_SEED_HEX},
        ),
        ("no-signer.json", {"key_version": 1, "private_key_hex": WRITER_SEED_HEX}),
    ]:
        bad = tmp_path / name
        bad.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ValueError):
            kernel.KernelSession(signing_key_path=str(bad))
    with pytest.raises(ValueError):
        kernel.KernelSession(signing_key_path=str(tmp_path / "missing.json"))


def test_p1_production_gate_requires_signing_and_refuses_hash_only(tmp_path, monkeypatch):
    monkeypatch.setenv(ka.AUTHORITATIVE_ENV, "1")
    monkeypatch.delenv(ka.DB_ENV, raising=False)
    monkeypatch.delenv(ka.KEYRING_ENV, raising=False)
    monkeypatch.delenv(ka.SIGNING_KEY_ENV, raising=False)
    monkeypatch.delenv(ka.JOURNAL_ENV, raising=False)
    db = tmp_path / "prod-signed.sqlite"
    keyring = _write_writer_keyring(tmp_path)
    signing_key = _write_signing_key(tmp_path)
    monkeypatch.setenv(ka.DB_ENV, str(db))
    monkeypatch.setenv(ka.KEYRING_ENV, str(keyring))
    # Missing signing key refuses startup.
    with pytest.raises(RuntimeError):
        KernelAuthority()
    monkeypatch.setenv(ka.SIGNING_KEY_ENV, str(signing_key))
    authority = KernelAuthority()
    registry = KernelBackedTaskRegistry(authority=authority)
    task = registry.create_task("signed production", created_by="planner")
    events = authority.stream_events(task.task_id)
    assert len(events) == 1
    assert events[0]["signatures"][0]["signer"] == WRITER_SIGNER
    stream_file = tmp_path / "prod_stream.jsonl"
    stream_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    policy = _policy(authority.anchor)
    reports = authority.verify_jsonl(str(stream_file), {"policy": policy})
    assert [r["status"] for r in reports] == ["pass"]
    assert reports[0]["signature_summary"]["verified"] == 1
    with pytest.raises(RuntimeError):
        authority.verify_jsonl(str(stream_file), {"policy": policy, "mode": "hash_only"})


def test_p1_sqlite_read_faults_raise_in_python(tmp_path):
    import sqlite3

    _anchor, policy = _anchor_policy()

    def seeded(tag):
        db = tmp_path / f"{tag}.sqlite"
        session = kernel.KernelSession(db_path=str(db))
        result = _commit(
            session,
            "task:fault",
            _create("fault"),
            _context(policy, command_id=f"cmd-{tag}"),
            policy,
            _snapshot(policy),
        )
        assert result["outcome"] == "accepted", result
        if tag == "fault-audit":
            submit = {"Submit": {"result_ref": "r1", "summary": "s", "confidence": 500000}}
            rejected = _commit(
                session,
                "task:fault",
                submit,
                _context(
                    policy,
                    actor="worker",
                    expected=1,
                    command_id="cmd-fault-audit-reject",
                ),
                policy,
                _snapshot(policy),
            )
            assert rejected["outcome"] == "rejected", rejected
            assert rejected.get("decision_hash") not in (None, ZERO), rejected
        return db, session

    db, session = seeded("fault-audit")
    assert json.loads(session.audit_records_json()) != []
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE audit_records SET record_bytes = X'C3'")
    with pytest.raises(ValueError):
        session.audit_records_json()

    db, session = seeded("fault-outbox")
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE outbox")
    with pytest.raises(ValueError):
        session.outbox_json()

    db, session = seeded("fault-commands")
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE commands")
    with pytest.raises(ValueError):
        session.command_record_json("research", "cmd-fault-commands")
    # Commit path cannot silently skip the idempotency lookup either.
    attempted = _commit(
        session,
        "task:fault",
        _create("again"),
        _context(policy, expected=1, command_id="cmd-after-drop"),
        policy,
        _snapshot(policy),
    )
    assert attempted["outcome"] == "rejected"
    assert attempted["code"] == "StoreError"

    db, session = seeded("fault-evidence")
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE decision_evidence")
    with pytest.raises(ValueError):
        session.decision_evidence_json("research", "cmd-fault-evidence")
