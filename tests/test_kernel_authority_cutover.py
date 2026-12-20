"""RG3 / RG5 evidence: the Rust kernel is the sole authoritative writer.

Python sends commands; Rust folds its own store, decides, creates canonical
V2 envelopes and commits them atomically. The Python chain is only a
projection of the committed envelopes. Any failure is fail-closed.

Requires the compiled Rust binding (`agentrsi_py`); the runtime write path
stays fail-closed, while environments without the binding skip this evidence
suite at collection.
"""

from __future__ import annotations

import json

import pytest

from adl_lite.agents.task import TaskRegistry, TaskStatus
from adl_lite.exceptions import GateViolationError
from adl_lite.kernel_authority import (
    KernelAuthority,
    KernelBackedGovernedTaskRegistry,
    KernelBackedTaskRegistry,
    _policy,
)
from adl_lite.maat.anchor import AnchorSpec
from adl_lite.maat.gates import GateKeeper, HandoffContext, count_rework_loops
from adl_lite.maat.locks import ResourceLockManager
from adl_lite.models import EventType

kernel = pytest.importorskip("agentrsi_py", reason="Rust kernel binding not built")

WRITER_SIGNER = "did:key:runbook-writer"
WRITER_KEY_VERSION = 1
WRITER_SEED_HEX = "57" * 32
WRITER_PUBLIC_HEX = "c84069fa2216c6edc1d52ca83aa11c267dd5440afa526090ca43ebd0ca86a9cf"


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


def _lifecycle(registry: TaskRegistry) -> str:
    task = registry.create_task("kernel cutover", created_by="planner")
    registry.claim(task.task_id, "worker")
    registry.submit(task.task_id, "worker", "result:1")
    registry.validate_result(task.task_id, "validator", True)
    registry.close(task.task_id, "planner", "accepted")
    return task.task_id


def test_every_authoritative_write_has_kernel_receipt():
    authority = KernelAuthority()
    registry = KernelBackedTaskRegistry(authority=authority)
    task_id = _lifecycle(registry)

    assert len(authority.receipts) == 5
    chain = registry.engine.chains[task_id]
    assert len(chain.events) == 5
    assert {r["event_type"] for r in authority.receipts} == {
        "task_create",
        "task_claim",
        "task_submit",
        "task_validate",
        "task_close",
    }
    assert all(len(r["decision_hash"]) == 64 for r in authority.receipts)
    # The projection carries the Rust-committed identity and payload.
    stored = authority.stream_events(task_id)
    assert [e["content"]["event_id"] for e in stored] == [e.event_id for e in chain.events]
    assert [e["hash"] for e in stored] == [r["event_hash"] for r in authority.receipts]
    rust_state = authority.state(task_id)
    assert rust_state["status"] == "closed"
    assert rust_state["version"] == 5
    assert len(authority.outbox()) == 5


def test_sqlite_rebuilds_store_and_projection_from_empty(tmp_path):
    db = tmp_path / "kernel.sqlite"
    authority = KernelAuthority(db_path=str(db))
    registry = KernelBackedTaskRegistry(authority=authority)
    task_id = _lifecycle(registry)
    original = registry.engine.chains[task_id]

    fresh = KernelAuthority(db_path=str(db))
    assert fresh.state(task_id)["version"] == 5
    rebuilt = fresh.rebuild_projection(task_id)
    assert [e.event_id for e in rebuilt.events] == [e.event_id for e in original.events]
    assert [e.event_type for e in rebuilt.events] == [e.event_type for e in original.events]
    assert [dict(e.payload) for e in rebuilt.events] == [dict(e.payload) for e in original.events]

    # Committed envelopes re-verify through the independent Rust audit.
    stream = tmp_path / "replayed.jsonl"
    stream.write_text(
        "\n".join(json.dumps(e) for e in fresh.stream_events(task_id)) + "\n",
        encoding="utf-8",
    )
    options = {"policy": _policy(authority.anchor), "mode": "hash_only"}
    reports = json.loads(kernel.verify_jsonl_binding(str(stream), json.dumps(options)))
    assert [r["status"] for r in reports] == ["pass"]
    assert reports[0]["event_count"] == 5
    # Missing policy evidence is never a silent pass.
    reports = json.loads(kernel.verify_jsonl_binding(str(stream), '{"mode": "hash_only"}'))
    assert [r["status"] for r in reports] == ["missing_evidence"]
    # The JSONL journal is export-only; it is refused as a write store.
    with pytest.raises(RuntimeError):
        KernelAuthority(journal_path=str(tmp_path / "kernel-journal.jsonl"))


def test_authoritative_switch_closes_plain_python_registry(monkeypatch, tmp_path):
    """ADLRSI_KERNEL_AUTHORITATIVE=1 makes the Python writer unavailable."""
    from adl_lite import kernel_authority as ka
    from adl_lite.maat.governed import GovernedTaskRegistry

    original_append = TaskRegistry._append
    original_create = TaskRegistry.create_task
    monkeypatch.setattr(ka, "kernel_enabled", lambda: True)
    if hasattr(TaskRegistry, "_kernel_write_guard"):
        delattr(TaskRegistry, "_kernel_write_guard")
    ka.enforce_authoritative_writes()
    try:
        with pytest.raises(GateViolationError):
            TaskRegistry().create_task("blocked")
        with pytest.raises(GateViolationError):
            GovernedTaskRegistry(anchor=AnchorSpec(enforce_identity=False)).create_task("blocked")
        # Kernel-backed registry remains writable under the same switch.
        keyring = _write_writer_keyring(tmp_path)
        signing_key = _write_signing_key(tmp_path)
        authority = KernelAuthority(
            db_path=str(tmp_path / "authoritative.sqlite"),
            keyring_path=str(keyring),
            signing_key_path=str(signing_key),
        )
        registry = KernelBackedTaskRegistry(authority=authority)
        task = registry.create_task("allowed", created_by="planner")
        assert len(authority.receipts) == 1
        committed = authority.stream_events(task.task_id)
        assert len(committed[0]["signatures"]) == 1
        assert committed[0]["signatures"][0]["signer"] == WRITER_SIGNER
    finally:
        TaskRegistry._append = original_append
        TaskRegistry.create_task = original_create
        if hasattr(TaskRegistry, "_kernel_write_guard"):
            delattr(TaskRegistry, "_kernel_write_guard")


def test_python_write_is_refused_without_kernel_commit():
    authority = KernelAuthority()
    registry = KernelBackedTaskRegistry(authority=authority)
    task = registry.create_task("no silent fallback", created_by="planner")
    chain = registry.engine.chains[task.task_id]
    before = len(chain.events)

    def refuse(*_args, **_kwargs):
        raise GateViolationError("rust_kernel:unavailable", "kernel refused write")

    authority.commit = refuse
    with pytest.raises(GateViolationError):
        registry.claim(task.task_id, "worker")
    assert len(chain.events) == before


def test_kernel_rejection_leaves_projection_untouched():
    authority = KernelAuthority()
    registry = KernelBackedTaskRegistry(authority=authority)
    task = registry.create_task("structure gate", created_by="planner")
    chain = registry.engine.chains[task.task_id]
    before = len(chain.events)
    # Bypass the Python transition guard: the Rust structure gate must refuse
    # a submit without result_ref, and nothing may enter the projection.
    with pytest.raises(GateViolationError) as excinfo:
        registry._append(task.task_id, EventType.TASK_SUBMIT, "worker", {})
    assert "InvalidStructure" in str(excinfo.value)
    assert len(chain.events) == before
    assert authority.state(task.task_id)["version"] == before


def test_rework_threshold_matches_python_oracle():
    anchor = AnchorSpec(rework_threshold=3, enforce_identity=False)
    authority = KernelAuthority(anchor=anchor)
    registry = KernelBackedTaskRegistry(authority=authority)
    task = registry.create_task("rework")
    for i in range(2):
        registry.claim(task.task_id, "did:key:w")
        registry.submit(task.task_id, "did:key:w", f"r{i}")
        registry.validate_result(task.task_id, "did:key:v", False)
    registry.claim(task.task_id, "did:key:w")
    registry.submit(task.task_id, "did:key:w", "r2")
    chain = registry.engine.chains[task.task_id]

    # Python oracle: same GateKeeper contract on the same projected history.
    # A registry is attached so the circuit breaker can see the chain (the
    # authoritative path supplies the folded rework count instead).
    from adl_lite.agents.identity import AgentRegistry

    oracle = GateKeeper(
        anchor, ResourceLockManager(), agents=AgentRegistry(registry.engine)
    ).validate(
        HandoffContext(
            task_id=task.task_id,
            event_type=EventType.TASK_VALIDATE,
            actor="validator",
            payload={"accepted": False, "confidence": 0.8, "critique": ""},
            current_status=TaskStatus.SUBMITTED,
        )
    )
    assert count_rework_loops(chain.events) == 2
    assert oracle.gate == "circuit_breaker"
    assert oracle.allowed is False

    before = len(chain.events)
    with pytest.raises(GateViolationError) as excinfo:
        registry.validate_result(task.task_id, "did:key:v", False)
    assert "ReworkThreshold" in str(excinfo.value)
    assert len(chain.events) == before


def test_governed_registry_commits_through_rust_without_python_audit_writes():
    authority = KernelAuthority(anchor=AnchorSpec(enforce_identity=False))
    registry = KernelBackedGovernedTaskRegistry(authority=authority)
    task = registry.create_task("governed")
    registry.claim(task.task_id, "did:key:w")
    registry.submit(task.task_id, "did:key:w", "res")
    registry.validate_result(task.task_id, "did:key:v", True)
    registry.close(task.task_id, "did:key:p", "accepted")

    chain = registry.engine.chains[task.task_id]
    assert [e.event_type.value for e in chain.events] == [
        "task_create",
        "task_claim",
        "task_submit",
        "task_validate",
        "task_close",
    ]
    assert len(authority.receipts) == 5
    assert len(authority.stream_events(task.task_id)) == 5
    assert registry.anchor is authority.anchor


def test_commit_is_idempotent_for_retried_command():
    authority = KernelAuthority()
    task_id = "task:idempotent"
    context = authority._command_context(task_id, "planner", [])
    fixed = dict(context)
    fixed["command_id"] = "cmd-fixed-1"
    command = {
        "Create": {
            "objective": "retry",
            "required_capabilities": [],
            "parent_task_id": None,
            "priority": 0,
            "scope": "public",
            "tenant": None,
            "input_ref": None,
            "db_ref": None,
        }
    }
    args = (
        task_id,
        json.dumps(command),
        json.dumps(fixed),
        json.dumps(_policy(authority.anchor)),
    )
    first = json.loads(authority.session.commit(*args))
    second = json.loads(authority.session.commit(*args))
    assert first["outcome"] == "accepted"
    assert second["outcome"] == "accepted"
    assert second.get("idempotent_replay") is True
    assert second["receipt"]["version"] == first["receipt"]["version"] == 1
    assert json.loads(authority.session.state_json(task_id))["version"] == 1
    assert len(authority.stream_events(task_id)) == 1
