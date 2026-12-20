"""Existing pytest suite exercised through the PyO3 migration binding.

The suite requires the compiled Rust binding. Environments without it skip
at collection instead of exercising a Python decision fallback; the runtime
entry point (`kernel_authority.load_kernel`) stays fail-closed. See blueprint
§13.1 / RG3.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

kernel = pytest.importorskip("agentrsi_py", reason="Rust kernel binding not built")

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "agentrsi-core"
if not (CORE / "golden" / "binding_fixtures.json").is_file():
    # CI layout: FIDES is checked out inside the agentrsi-core repository.
    CORE = ROOT
FIXTURES = json.loads((CORE / "golden" / "binding_fixtures.json").read_text(encoding="utf-8"))
DECISIONS = json.loads((CORE / "golden" / "decisions.json").read_text(encoding="utf-8"))


def _command(vector: dict) -> dict:
    """Map a Python GateKeeper vector to the Rust TaskCommand wire format."""
    event_type = vector["event_type"]
    payload = vector.get("payload", {})
    if event_type == "task_create":
        return {
            "Create": {
                "objective": payload.get("objective", "x"),
                "required_capabilities": payload.get("required_capabilities", []),
                "parent_task_id": payload.get("parent_task_id"),
                "priority": payload.get("priority", 0),
                "scope": payload.get("scope", "public"),
                "tenant": payload.get("tenant"),
                "input_ref": payload.get("input_ref"),
                "db_ref": payload.get("db_ref"),
            }
        }
    if event_type == "task_claim":
        return {"Claim": {"agent_did": payload.get("agent_did", ""), "resource": None}}
    if event_type == "task_assign":
        return {"Assign": {"agent_did": payload.get("agent_did", "")}}
    if event_type == "task_submit":
        return {
            "Submit": {
                "result_ref": payload.get("result_ref", ""),
                "summary": payload.get("summary", ""),
                "confidence": int(payload.get("confidence", 0.5) * 1_000_000),
            }
        }
    if event_type == "task_validate":
        return {
            "Validate": {
                "accepted": payload.get("accepted", False),
                "confidence": int(payload.get("confidence", 0.8) * 1_000_000),
                "critique": payload.get("critique", ""),
            }
        }
    if event_type == "task_close":
        return {
            "Close": {"outcome": payload.get("outcome", ""), "reason": payload.get("reason", "")}
        }
    raise AssertionError(f"unmapped event type: {event_type}")


def test_binding_exposes_migration_interface():
    assert kernel.__version__
    for name in ("decide_json", "fold_json", "verify_jsonl_binding", "legacy_hash_json"):
        assert callable(getattr(kernel, name))
    assert hasattr(kernel, "KernelSession")


@pytest.mark.parametrize("vector", DECISIONS, ids=[v["name"] for v in DECISIONS])
def test_decide_json_matches_python_gatekeeper(vector):
    context = dict(FIXTURES["context"])
    context["actor"] = vector["actor"]
    state = dict(FIXTURES["state"])
    state["status"] = vector["current_status"]
    snapshot = {
        "schema_version": kernel.DECISION_CONTEXT_SCHEMA_VERSION,
        "policy_revision": FIXTURES["policy"]["policy_ref"],
        "known_capabilities": [],
        "known_parents": [],
        "active_actors": [vector["actor"]],
    }
    result = json.loads(
        kernel.decide_json(
            json.dumps(_command(vector)),
            json.dumps(state),
            json.dumps(context),
            json.dumps(FIXTURES["policy"]),
            json.dumps(snapshot),
        )
    )
    assert (result["outcome"] == "accepted") is vector["allowed"], (vector["name"], result)


def test_fold_json_is_deterministic_and_links_head():
    envelope = json.dumps(FIXTURES["envelope"])
    first = kernel.fold_json(json.dumps({"status": "open"}), envelope)
    second = kernel.fold_json(json.dumps({"status": "open"}), envelope)
    assert first == second
    folded = json.loads(first)
    assert folded["version"] == FIXTURES["envelope"]["content"]["stream_version"]
    assert folded["head_hash"] == FIXTURES["envelope"]["hash"]


def test_fold_json_performs_semantic_fold_for_full_task_state():
    """A complete TaskState is folded semantically, not just head-linked."""
    state = dict(FIXTURES["state"])
    state["stream_id"] = "task:t1"
    envelope = FIXTURES["envelope"]
    folded = json.loads(kernel.fold_json(json.dumps(state), json.dumps(envelope)))
    assert folded["objective"] == "x"
    assert folded["version"] == envelope["content"]["stream_version"]
    assert folded["head_hash"] == envelope["hash"]
    assert folded["status"] == "open"


def test_legacy_hash_json_reproduces_python_corpus():
    """§2.3(1): every pre-rewrite event is readable and verifiable in Rust."""
    corpus = (CORE / "golden" / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
    for line in corpus:
        event = json.loads(line)
        assert kernel.legacy_hash_json(json.dumps(event)) == event["hash"]


def test_verify_jsonl_binding_detects_tampering():
    envelope = FIXTURES["envelope"]
    # Use mkdtemp (no automatic rmtree): some sandboxed CI hosts interfere
    # with recursive deletes, and the test must not depend on cleanup.
    tmp = Path(tempfile.mkdtemp(prefix="agentrsi-binding-"))
    good = tmp / "good.jsonl"
    good.write_text(json.dumps(envelope) + "\n", encoding="utf-8")
    # Default mode is full: unsigned fixtures are missing evidence.
    reports = json.loads(kernel.verify_jsonl_binding(str(good), "{}"))
    assert len(reports) == 1
    assert reports[0]["status"] == "missing_evidence"
    # Legacy unsigned fixtures require the explicit hash_only mode.
    reports = json.loads(kernel.verify_jsonl_binding(str(good), '{"mode": "hash_only"}'))
    assert len(reports) == 1
    assert reports[0]["status"] == "pass"

    tampered = json.loads(json.dumps(envelope))
    tampered["hash"] = "0" * 64
    bad = tmp / "bad.jsonl"
    bad.write_text(json.dumps(tampered) + "\n", encoding="utf-8")
    reports = json.loads(kernel.verify_jsonl_binding(str(bad), '{"mode": "hash_only"}'))
    assert reports[0]["status"] != "pass"
