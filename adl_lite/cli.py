"""
ADL Lite — command-line interface (stdlib argparse).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .agents.identity import AgentRole
from .events.consensus import ConsensusEngine
from .exceptions import ADLConsensusError, ADLOntologyError, ADLTemplateError
from .logging_config import get_logger
from .memory import ADLMemory
from .models import DiscoveryStatus, Event, EventChain
from .ontology import OntologyManager
from .parser import ADLParseError, parse_file
from .validator import ADLValidator

logger = get_logger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _default_state_path(db_path: str | None) -> Path:
    if db_path:
        p = Path(db_path)
        return p.with_suffix(p.suffix + ".consensus.json")
    return Path("adl_consensus.json")


def _load_engine(state_path: Path) -> ConsensusEngine:
    engine = ConsensusEngine(dev_mode=True)  # CLI defaults to dev mode for backward compat
    if not state_path.exists():
        return engine

    data = json.loads(state_path.read_text(encoding="utf-8"))
    for cid, events_data in data.get("chains", {}).items():
        chain = EventChain(concept_id=cid)
        for raw in events_data:
            event = Event(
                concept_id=cid,
                event_type=raw.get("event_type", "register"),
                actor=raw.get("actor", "system"),
                reasoning=raw.get("reasoning", raw.get("reason", "")),
                timestamp=raw.get("timestamp", ""),
                payload=raw.get("payload", {}),
            )
            # Preserve original event_id, hash, prev_hash, and (M1a) signature /
            # proof / previous_event_id for round-trip fidelity. Old state files
            # without these keys fall back to defaults (backward compatible).
            # EAL axiom 14 requires proofs on EXECUTE/ATTEST events to survive
            # the state round-trip — covered by the generic loop below.
            # Events are frozen: write through object.__setattr__.
            for key in ("event_id", "hash", "_prev_hash", "previous_event_id", "signature"):
                if key in raw:
                    object.__setattr__(event, key, raw[key])
            if "proof" in raw:
                object.__setattr__(event, "proof", raw["proof"])
            chain.append(event)
        engine.chains[cid] = chain
    return engine


def _save_engine(engine: ConsensusEngine, state_path: Path) -> None:
    payload = {
        "chains": {
            cid: [
                {
                    "event_id": e.event_id,
                    "event_type": e.event_type.value,
                    "actor": e.actor,
                    "reasoning": e.reasoning,
                    "timestamp": e.timestamp,
                    "hash": e.hash,
                    "_prev_hash": getattr(e, "_prev_hash", ""),
                    "previous_event_id": e.previous_event_id,
                    "signature": e.signature,
                    "proof": e.proof,
                    "payload": e.payload,
                }
                for e in chain.events
            ]
            for cid, chain in engine.chains.items()
        }
    }
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _cmd_parse(args: argparse.Namespace) -> int:
    try:
        doc = parse_file(args.file, strict_template=getattr(args, "strict_template", False))
    except (ADLParseError, OSError, ValueError, ADLTemplateError) as exc:
        print(f"parse error: {exc}", file=sys.stderr)
        return 1

    if args.output == "json":
        print(doc.model_dump_json(indent=2))
    else:
        fm = doc.front_matter
        print(f"adl_id:     {fm.adl_id}")
        print(f"adl_type:   {fm.adl_type.value}")
        print(f"status:     {fm.status.value} {fm.status_badge}")
        print(f"scope:      {fm.scope}")
        print(f"capability: {doc.concept_name}")
        print(f"relations:  {len(doc.relations)}")
        print(f"evidence:   {len(doc.evidence)}")
        print(f"seals:      {len(doc.seals)}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    if args.shacl:
        shacl = True
    elif args.no_shacl:
        shacl = False
    else:
        shacl = None  # auto-detect

    validator = ADLValidator(shacl=shacl, strict=args.strict)
    any_errors = False

    for path_str in args.files:
        path = Path(path_str)
        try:
            doc = parse_file(path, strict_template=getattr(args, "strict_template", False))
        except (ADLParseError, OSError, ValueError, ADLTemplateError) as exc:
            print(f"{path}: parse error: {exc}", file=sys.stderr)
            any_errors = True
            continue

        errors = validator.validate_document(doc)
        if errors:
            any_errors = True
            print(f"{path}: FAIL ({len(errors)} error(s))", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
        else:
            print(f"{path}: OK")

    return 1 if any_errors else 0


def _cmd_shacl(args: argparse.Namespace) -> int:
    from .interchange.shacl_validation import validate_adl_document as shacl_validate

    all_pass = True
    for path_str in args.files:
        p = Path(path_str)
        try:
            doc = parse_file(str(p))
            conforms, report = shacl_validate(doc)
            if conforms:
                print(f"{p.name}: SHACL OK")
            else:
                print(f"{p.name}: SHACL FAILED")
                for line in report.splitlines():
                    if line.strip():
                        print(f"  {line.strip()}")
                all_pass = False
        except Exception as e:
            print(f"{p.name}: ERROR — {e}", file=sys.stderr)
            all_pass = False

    return 0 if all_pass else 1


def _cmd_store(args: argparse.Namespace) -> int:
    try:
        doc = parse_file(args.file, strict_template=getattr(args, "strict_template", False))
    except (ADLParseError, OSError, ValueError, ADLTemplateError) as exc:
        print(f"store error: {exc}", file=sys.stderr)
        return 1

    mem = ADLMemory(db_path=args.db)
    mem.store(doc)
    mem.close()
    print(f"stored {doc.adl_id} -> {args.db}")
    return 0


def _cmd_related(args: argparse.Namespace) -> int:
    mem = ADLMemory(db_path=args.db)
    related = mem.find_related(args.adl_id, depth=args.depth)
    mem.close()

    if not related:
        print(f"no related capabilities for {args.adl_id} (depth={args.depth})")
        return 0

    for concept, relation, conf in related:
        print(f"{concept}\t{relation}\t{conf:.2f}")
    return 0


def _cmd_consensus_register(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    engine = _load_engine(state_path)

    if args.file:
        try:
            doc = parse_file(args.file, strict_template=getattr(args, "strict_template", False))
        except (ADLParseError, OSError, ValueError, ADLTemplateError) as exc:
            print(f"register error: {exc}", file=sys.stderr)
            return 1
        adl_id = doc.adl_id
        engine.register(doc)
    elif args.adl_id:
        if args.adl_id in engine.chains:
            print(f"already registered: {args.adl_id}")
        else:
            from .models import ADLDocument, ADLFrontMatter, ADLType, ProvisionalNames

            stub = ADLDocument(
                front_matter=ADLFrontMatter(
                    adl_type=ADLType.CONCEPT,
                    adl_id=args.adl_id,
                    scope="public",
                    provisional_names=ProvisionalNames(en=args.adl_id),
                )
            )
            engine.register(stub)
        adl_id = args.adl_id
    else:
        print("register requires --file or --adl-id", file=sys.stderr)
        return 1

    _save_engine(engine, state_path)
    print(f"registered {adl_id}")
    return 0


def _cmd_consensus_transition(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    engine = _load_engine(state_path)

    try:
        target = DiscoveryStatus(args.to)
    except ValueError:
        print(f"invalid status: {args.to}", file=sys.stderr)
        return 1

    try:
        entry = engine.transition(
            args.adl_id,
            target,
            actor=args.actor,
            reason=args.reason or "",
        )
    except (KeyError, ValueError, ADLConsensusError) as exc:
        print(f"transition error: {exc}", file=sys.stderr)
        return 1

    if entry is None:
        print("transition failed: no event returned", file=sys.stderr)
        return 1

    _save_engine(engine, state_path)
    print(f"transition {args.adl_id} -> {entry.event_type.value} (actor={entry.actor})")
    return 0


def _cmd_ontology_query(args: argparse.Namespace) -> int:
    ontology_path = Path(args.ontology) if args.ontology else None
    try:
        mgr = OntologyManager(ontology_path)
        data = mgr.query_schema(
            predicate=args.predicate,
            from_status=args.from_status,
            to_status=args.to_status,
        )
    except (FileNotFoundError, ValueError, ADLOntologyError) as exc:
        print(f"ontology error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(data, indent=2))
        return 0

    print(f"ontology: {data['path']}")
    print(f"version:  {data['version'] or '?'}")
    print(f"classes:  {len(data['classes'])}")
    print(f"predicates ({len(data['predicates'])}): {', '.join(data['predicates']) or '(none)'}")
    print(f"scope_prefixes: {', '.join(data['scope_prefixes'])}")
    print(f"mapping_types: {', '.join(data['mapping_types'])}")

    if args.predicate:
        valid = data.get("predicate_valid", False)
        print(f"predicate '{args.predicate}': {'valid' if valid else 'unknown'}")
        if valid:
            allowed = data.get("allowed_mapping_types", [])
            print(f"  allowed_mapping_types: {', '.join(allowed) or '(any)'}")

    if args.from_status or args.to_status:
        if args.from_status and args.to_status:
            ok = data.get("is_valid_transition", False)
            print(
                f"transition {args.from_status} -> {args.to_status}: "
                f"{'allowed' if ok else 'denied'}"
            )
        elif args.from_status:
            targets = data["allowed_transitions"].get(args.from_status, [])
            print(f"from {args.from_status}: {', '.join(targets) or '(terminal)'}")

    if not args.from_status and not args.predicate:
        print("status_transitions:")
        for status, targets in sorted(data["allowed_transitions"].items()):
            label = ", ".join(targets) if targets else "(terminal)"
            print(f"  {status}: {label}")

    return 0


def _cmd_ontology_validate(args: argparse.Namespace) -> int:
    ontology_path = Path(args.ontology) if args.ontology else None
    try:
        mgr = OntologyManager(ontology_path)
    except (FileNotFoundError, ValueError, ADLOntologyError) as exc:
        print(f"ontology error: {exc}", file=sys.stderr)
        return 1

    print(f"ontology: {mgr.path}")
    print(f"version:  {mgr.version or '?'}")
    print(f"classes:  {len(mgr.list_classes())}")
    print(f"predicates: {len(mgr.list_predicates())}")
    print(f"statuses: {len(mgr.status_transition_graph())}")

    paths: list[Path] = [Path(p) for p in args.files]
    if args.examples:
        paths.extend(sorted((_REPO_ROOT / "examples").glob("*.md")))
    if args.aml and (_REPO_ROOT / "data" / "aml" / "concepts").is_dir():
        paths.extend(sorted((_REPO_ROOT / "data" / "aml" / "concepts").glob("*.md")))

    if not paths:
        return 0

    validator = ADLValidator(strict=True, ontology=mgr)
    any_errors = False
    for path in paths:
        try:
            doc = parse_file(path, strict_template=getattr(args, "strict_template", False))
        except (ADLParseError, OSError, ValueError, ADLTemplateError) as exc:
            print(f"{path}: parse error: {exc}", file=sys.stderr)
            any_errors = True
            continue

        errors = validator.validate_document(doc)
        if errors:
            any_errors = True
            print(f"{path}: FAIL ({len(errors)} error(s))", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
        else:
            print(f"{path}: OK")

    return 1 if any_errors else 0


def _cmd_anchor(args: argparse.Namespace) -> int:
    import json as _json

    from .key_registry import TransparencyAnchor

    state_path = Path(args.state)
    engine = _load_engine(state_path)

    if not engine.chains:
        print("no chains to anchor", file=sys.stderr)
        return 1

    chains = list(engine.chains.values())
    anchor = TransparencyAnchor(args.output)
    value = anchor.anchor(chains, use_merkle=args.merkle)
    mode = "Merkle" if args.merkle else "flat"
    print(f"anchored {len(chains)} chains -> {args.output} ({mode}: {value})")

    if args.merkle and args.proofs_dir:
        proofs_dir = Path(args.proofs_dir)
        proofs_dir.mkdir(parents=True, exist_ok=True)
        for chain in chains:
            proof = anchor.prove_inclusion(chain)
            if proof:
                path = proofs_dir / f"{chain.concept_id}.proof.json"
                path.write_text(_json.dumps(proof.__dict__, indent=2), encoding="utf-8")
        print(f"wrote inclusion proofs -> {proofs_dir}")
    return 0


def _cmd_verify_anchor(args: argparse.Namespace) -> int:
    from .key_registry import TransparencyAnchor

    anchor = TransparencyAnchor(args.file)
    if args.commit:
        ok = anchor.verify_anchor_at_commit(args.commit)
        if ok:
            print(f"anchor verified at commit {args.commit}")
            return 0
        print(f"anchor NOT verified at commit {args.commit}", file=sys.stderr)
        return 1

    if not anchor.anchor_path.exists():
        print("anchor file not found", file=sys.stderr)
        return 1

    # Load chains from state to verify against anchor
    state_path = Path(getattr(args, "state", _default_state_path(None)))
    engine = _load_engine(state_path)

    # Attach loaded chains to the anchor so verify_anchor() computes the correct expected hash
    chains = list(engine.chains.values())
    anchor._last_chains = chains
    # If the anchor was created with --merkle, also compute the Merkle tree so
    # verify_anchor() compares against the Merkle root rather than a flat SHA-256.
    if anchor.anchor_path.exists():
        content = anchor.anchor_path.read_text(encoding="utf-8")
        if "Merkle" in content:
            anchor._last_tree = anchor._compute_merkle_anchor(chains)

    ok = anchor.verify_anchor()
    if ok:
        print("anchor OK")
        # Verify each chain's integrity against the loaded state
        if engine.chains:
            chain_results = engine.verify_all()
            failures = [cid for cid, intact in chain_results.items() if not intact]
            if failures:
                print(f"chain integrity failures: {failures}", file=sys.stderr)
                return 1
            print(f"all {len(chain_results)} chains verified")
        return 0
    print("anchor MISMATCH", file=sys.stderr)
    return 1


def _cmd_verify_inclusion(args: argparse.Namespace) -> int:
    import json as _json

    from .evidence.merkle import MerkleProof
    from .key_registry import TransparencyAnchor

    state_path = Path(args.state)
    engine = _load_engine(state_path)

    if args.adl_id not in engine.chains:
        print(f"not registered: {args.adl_id}", file=sys.stderr)
        return 1

    proof_path = Path(args.proof)
    if not proof_path.exists():
        print(f"proof file not found: {args.proof}", file=sys.stderr)
        return 1

    data = _json.loads(proof_path.read_text(encoding="utf-8"))
    proof = MerkleProof(**data)
    anchor = TransparencyAnchor(args.anchor)
    ok = anchor.verify_inclusion(engine.chains[args.adl_id], proof)
    if ok:
        print(f"{args.adl_id}: inclusion proof OK")
        return 0
    print(f"{args.adl_id}: inclusion proof FAILED", file=sys.stderr)
    return 1


def _cmd_verify_batch(args: argparse.Namespace) -> int:
    import json as _json

    from .evidence.merkle import MerkleProof
    from .key_registry import TransparencyAnchor

    state_path = Path(args.state) if args.state else _default_state_path(None)
    engine = _load_engine(state_path)

    anchor_path = Path(args.anchor)
    if not anchor_path.exists():
        print(f"anchor file not found: {args.anchor}", file=sys.stderr)
        return 1

    content = anchor_path.read_text(encoding="utf-8")
    root_line = next((line for line in content.split("\n") if "Root:" in line), "")
    merkle_root = root_line.split("`")[1] if "`" in root_line else ""

    proofs_dir = Path(args.proofs_dir) if args.proofs_dir else Path(".adl/proofs")

    proofs: dict = {}
    if proofs_dir.exists():
        for pf in sorted(proofs_dir.glob("*.proof.json")):
            data = _json.loads(pf.read_text(encoding="utf-8"))
            proof = MerkleProof(**data)
            cid = pf.stem.replace(".proof", "")
            proofs[cid] = proof

    chains = list(engine.chains.values())
    if not chains:
        print("no chains loaded", file=sys.stderr)
        return 1

    results = TransparencyAnchor.verify_batch(chains, merkle_root, proofs)

    passed = sum(1 for v in results.values() if v)
    total = len(results)

    if passed == total:
        print(f"all {total} chains verified")
        return 0

    for cid, ok in results.items():
        if not ok:
            print(f"  FAILED: {cid}", file=sys.stderr)
    print(f"{passed}/{total} chains verified, {total - passed} failed", file=sys.stderr)
    return 1


def _cmd_normalize(args: argparse.Namespace) -> int:
    from .parser import parse_file

    input_dir = Path(args.input_dir)
    if not input_dir.is_dir():
        print(f"input-dir not found: {input_dir}", file=sys.stderr)
        return 1

    try:
        from .canonicalization import CanonicalizationEngine, OpenAILLMBackend
        from .vector_index import VectorIndex
    except ImportError as exc:
        print(
            f"VectorIndex/CanonicalizationEngine dependencies are missing: {exc}\n"
            'Install embeddings extras with: pip install -e ".[embeddings]"',
            file=sys.stderr,
        )
        return 1

    backend = None
    if args.llm_provider == "openai":
        try:
            backend = OpenAILLMBackend(model=args.llm_model)
        except ImportError as exc:
            print(
                f"OpenAI backend is not available: {exc}\n"
                'Install with: pip install -e ".[embeddings]"',
                file=sys.stderr,
            )
            return 1

    try:
        vector_index = VectorIndex()
    except ImportError as exc:
        print(
            f"Could not create VectorIndex: {exc}\n"
            'Install embeddings extras with: pip install -e ".[embeddings]"',
            file=sys.stderr,
        )
        return 1

    memory = ADLMemory(vector_index=vector_index)

    parsed = 0
    for path in sorted(input_dir.glob("*.md")):
        try:
            doc = parse_file(path)
        except Exception as exc:
            print(f"{path}: parse error: {exc}", file=sys.stderr)
            continue
        memory.store_with_events(doc)
        parsed += 1

    engine = CanonicalizationEngine(
        vector_index=vector_index,
        llm=backend,
        threshold=args.threshold,
    )
    results = engine.normalize(dry_run=not args.execute)

    if args.json:
        print(json.dumps(results, indent=2, default=str))
    else:
        print(f"Parsed {parsed} documents; found {len(results)} candidate cluster(s).")
        for r in results:
            cluster = ", ".join(r["cluster"])
            print(f"\nCluster: {cluster}")
            print(f"  canonical: {r['proposal'].get('canonical_adl_id')}")
            print(f"  actions: {len(r['actions'])}")
            print(f"  executed: {r.get('executed', False)}")

    return 0


def _cmd_consensus_verify(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    engine = _load_engine(state_path)

    if args.adl_id not in engine.chains:
        print(f"not registered: {args.adl_id}", file=sys.stderr)
        return 1

    ok = engine.chains[args.adl_id].verify_integrity()
    status = engine.get_status(args.adl_id).value
    if ok:
        print(f"{args.adl_id}: chain OK (status={status})")
        return 0
    print(f"{args.adl_id}: chain INTEGRITY FAILED", file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------
# Agent identity commands (M1b)
# ---------------------------------------------------------------------------


def _cmd_agent_register(args: argparse.Namespace) -> int:
    from .tools import adl_agent_register

    caps = [c.strip() for c in (args.capabilities or "").split(",") if c.strip()]
    result = adl_agent_register(
        args.name,
        args.role,
        model=args.model,
        capabilities=caps,
        scope=args.scope,
        public_key=args.public_key,
        state=args.state,
    )
    if not result.get("ok"):
        print(f"agent register error: {result.get('error')}", file=sys.stderr)
        return 1
    print(
        f"registered agent {result['did']} "
        f"(status={result['status']}, validators={result['validator_count']})"
    )
    return 0


def _cmd_agent_attest(args: argparse.Namespace) -> int:
    from .tools import adl_agent_attest

    result = adl_agent_attest(args.did, args.signature, proof=None, state=args.state)
    if not result.get("ok"):
        print(f"agent attest error: {result.get('error')}", file=sys.stderr)
        return 1
    print(f"attested {result['did']} (status={result['status']})")
    return 0


def _cmd_agent_validate(args: argparse.Namespace) -> int:
    from .tools import adl_agent_validate

    result = adl_agent_validate(
        args.did,
        args.actor_did,
        reason=args.reason,
        confidence=args.confidence,
        signature=args.signature,
        admin=args.admin,
        state=args.state,
    )
    if not result.get("ok"):
        print(f"agent validate error: {result.get('error')}", file=sys.stderr)
        return 1
    print(f"validated {result['did']} via {result['actor']} (status={result['status']})")
    return 0


def _cmd_agent_list(args: argparse.Namespace) -> int:
    from .tools import adl_agent_list

    result = adl_agent_list(scope=args.scope, state=args.state)
    for a in result.get("agents", []):
        print(f"{a['did']}\t{a['role']}\t{a['status']}\t{a['name']}")
    print(f"total: {result.get('total', 0)}")
    return 0


def _cmd_agent_show(args: argparse.Namespace) -> int:
    from .tools import adl_agent_get

    result = adl_agent_get(args.did, state=args.state)
    if not result.get("ok"):
        print(f"agent show error: {result.get('error')}", file=sys.stderr)
        return 1
    for key in ("did", "role", "name", "model", "scope", "status"):
        print(f"{key}: {result.get(key, '')}")
    print("capabilities: " + ", ".join(result.get("capabilities", [])))
    return 0


def _cmd_agent_deprecate(args: argparse.Namespace) -> int:
    from .tools import adl_agent_deprecate

    result = adl_agent_deprecate(args.did, args.actor, reason=args.reason, state=args.state)
    if not result.get("ok"):
        print(f"agent deprecate error: {result.get('error')}", file=sys.stderr)
        return 1
    print(f"deprecated {result['did']} (status={result['status']})")
    return 0


def _cmd_agent_reputation(args: argparse.Namespace) -> int:
    """M4: weak-signal reputation for an agent (ranking only, P1-7)."""
    from .tools import adl_agent_reputation

    result = adl_agent_reputation(args.did, state=args.state)
    if not result.get("ok"):
        print(f"agent reputation error: {result.get('error')}", file=sys.stderr)
        return 1
    print(f"did: {result['did']}")
    print(f"score_v2: {result['score_v2']:.3f} (weak signal — ranking only)")
    print(
        f"validate_count: {result['validate_count']} | "
        f"submit/accepted: {result['submit_count']}/{result['accepted_count']}"
    )
    print(
        f"task_success_rate: {result['task_success_rate']:.2f} | "
        f"fork_merge_rate: {result['fork_merge_rate']:.2f} | "
        f"deprecation_rate: {result['deprecation_rate']:.2f}"
    )
    return 0


def _cmd_agent_trust_check(args: argparse.Namespace) -> int:
    """M4: run the trust model (B1-B4) against a discovery chain."""
    from .tools import adl_agent_trust_check

    result = adl_agent_trust_check(
        args.did,
        state=args.state,
        diversity=args.diversity,
        min_reputation=args.min_reputation,
    )
    if not result.get("ok") and "error" in result:
        print(f"trust-check error: {result.get('error')}", file=sys.stderr)
        return 1
    print(f"did: {result['did']} | valid: {result.get('valid')}")
    for err in result.get("errors", []):
        print(f"  - {err}")
    print(
        f"distinct_validators: {result.get('distinct_validators')} | "
        f"diversity_satisfied: {result.get('diversity_satisfied')}"
    )
    return 0 if result.get("valid") else 1


def _cmd_runtime_run(args: argparse.Namespace) -> int:
    """M3: run one agent runtime loop in-process (single-process deployment,
    P1-4), enqueue a task, wait for it, then stop."""
    import asyncio
    import time

    from .agents.bus import TaskQueue
    from .agents.identity import AgentProfile, AgentRegistry, AgentRole
    from .agents.runtime import RuntimeManager
    from .agents.task import TaskRegistry

    state_path = Path(args.state) if args.state else _default_state_path(None)
    engine = _load_engine(state_path)
    agent_registry = AgentRegistry(engine=engine)
    task_registry = TaskRegistry(engine=engine)
    queue = TaskQueue(task_registry, lease_ttl=args.lease_ttl)
    mgr = RuntimeManager(engine, task_registry, queue, agent_registry)

    did = args.did or f"did:key:cli-{args.name or 'runtime'}"
    profile = agent_registry.get_agent(did)
    if profile is None:
        profile = AgentProfile(
            did=did,
            role=AgentRole(args.role),
            name=args.name or did,
            capabilities=args.capabilities or ["depends-on"],
        )
        agent_registry.register_agent(profile)

    task = task_registry.create_task(
        objective=args.objective or "land a capability from the task material",
        required_capabilities=args.capabilities or ["depends-on"],
        created_by=did,
        input_ref=args.input,
    )

    async def _run_once() -> dict:
        # start() creates asyncio tasks -> must run inside a live loop
        # (single-process deployment, P1-4).
        mgr.start(did, profile)
        await queue.enqueue(task)
        deadline = time.time() + args.timeout
        while time.time() < deadline:
            st = mgr.status()
            if st["agents"].get(did, {}).get("tasks_done", 0) >= 1:
                break
            await asyncio.sleep(0.1)
        final = mgr.status()  # capture BEFORE stop_all (stop clears agents)
        await mgr.stop_all()
        return final

    status = asyncio.run(_run_once())
    done = status["agents"].get(did, {}).get("tasks_done", 0)
    if done < 1:
        print(f"runtime run timed out after {args.timeout}s (no task completed)", file=sys.stderr)
        return 1
    view = task_registry.get_task(task.task_id)
    print(f"task {task.task_id} -> {view.status.value} result_ref={view.result_ref}")
    print(f"runtime status: {status}")
    return 0


def _cmd_runtime_approve(args: argparse.Namespace) -> int:
    """M3: approve a pending human checkpoint (single-process only, P1-4)."""
    from .agents.runtime import approve_checkpoint, pending_checkpoints

    if args.task_id == "all":
        ids = pending_checkpoints()
        ok = sum(1 for t in ids if approve_checkpoint(t, approved=not args.reject))
        print(f"approved {ok}/{len(ids)} checkpoints: {ids}")
        return 0
    ok = approve_checkpoint(args.task_id, approved=not args.reject)
    if not ok:
        print(f"no pending checkpoint for {args.task_id}", file=sys.stderr)
        return 1
    print(f"{'rejected' if args.reject else 'approved'} checkpoint {args.task_id}")
    return 0


# ---------------------------------------------------------------------------
# Task commands (M2)
# ---------------------------------------------------------------------------


def _cmd_task_create(args: argparse.Namespace) -> int:
    from .tools import adl_task_create

    caps = [c.strip() for c in (args.capabilities or "").split(",") if c.strip()]
    result = adl_task_create(
        args.objective,
        capabilities=caps,
        created_by=args.created_by,
        priority=args.priority,
        scope=args.scope,
        state=args.state,
    )
    if not result.get("ok"):
        print(f"task create error: {result.get('error')}", file=sys.stderr)
        return 1
    print(f"created {result['task_id']} (status={result['status']})")
    return 0


def _cmd_task_claim(args: argparse.Namespace) -> int:
    from .tools import adl_task_claim

    result = adl_task_claim(args.task_id, args.agent_did, state=args.state)
    if not result.get("ok"):
        print(f"task claim error: {result.get('error')}", file=sys.stderr)
        return 1
    print(f"claimed {result['task_id']}")
    return 0


def _cmd_task_submit(args: argparse.Namespace) -> int:
    from .tools import adl_task_submit

    result = adl_task_submit(
        args.task_id,
        args.agent_did,
        args.result_ref,
        summary=args.summary,
        confidence=args.confidence,
        state=args.state,
    )
    if not result.get("ok"):
        print(f"task submit error: {result.get('error')}", file=sys.stderr)
        return 1
    print(f"submitted {result['task_id']} -> {result['result_ref']}")
    return 0


def _cmd_task_validate(args: argparse.Namespace) -> int:
    from .tools import adl_task_validate

    result = adl_task_validate(
        args.task_id,
        args.validator_did,
        args.accept,
        confidence=args.confidence,
        critique=args.critique,
        state=args.state,
    )
    if not result.get("ok"):
        print(f"task validate error: {result.get('error')}", file=sys.stderr)
        return 1
    print(f"validated {result['task_id']} (accepted={args.accept})")
    return 0


def _cmd_task_close(args: argparse.Namespace) -> int:
    from .tools import adl_task_close

    result = adl_task_close(
        args.task_id, args.outcome, args.actor, reason=args.reason, state=args.state
    )
    if not result.get("ok"):
        print(f"task close error: {result.get('error')}", file=sys.stderr)
        return 1
    print(f"closed {result['task_id']} (outcome={args.outcome})")
    return 0


def _cmd_task_list(args: argparse.Namespace) -> int:
    from .tools import adl_task_list

    result = adl_task_list(status=args.status, state=args.state)
    for t in result.get("tasks", []):
        print(f"{t['task_id']}\t{t['status']}\tprio={t['priority']}\t{t['objective'][:50]}")
    print(f"total: {result.get('total', 0)}")
    return 0


def _cmd_task_show(args: argparse.Namespace) -> int:
    from .tools import adl_task_get

    result = adl_task_get(args.task_id, state=args.state)
    if not result.get("ok"):
        print(f"task show error: {result.get('error')}", file=sys.stderr)
        return 1
    for key in ("task_id", "status", "objective", "result_ref"):
        print(f"{key}: {result.get(key, '')}")
    print("required_capabilities: " + ", ".join(result.get("required_capabilities", [])))
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    """Start the ADL Lite MCP tool server (requires the [mcp] extra).

    Two exit paths:
      * mcp package not installed -> install guidance + exit 1
      * success                   -> blocks serving on the chosen transport
    """
    try:
        from .mcp_server import create_mcp_server
    except ImportError as exc:
        print(
            "The MCP server requires the optional 'mcp' extra.\n"
            "Install it with: pip install adl-lite[mcp]",
            file=sys.stderr,
        )
        print(f"(detail: {exc})", file=sys.stderr)
        return 1

    server = create_mcp_server(state_path=args.state_path)
    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        # FastMCP reads host/port for streamable-http from its settings.
        try:
            server.settings.port = args.port
        except AttributeError:
            # Older FastMCP versions expose no mutable settings.port —
            # fall back to the library default port.
            logger.debug("FastMCP settings.port unavailable; using library default port")
        server.run(transport="streamable-http")
    return 0


def _cmd_neo4j_status(args: argparse.Namespace) -> int:
    """Check Neo4j connection status and node count.

    Three exit paths:
      * driver not installed  -> graceful degradation message + exit 1
      * connection failure    -> readable error + exit 1
      * success               -> prints status + node count, exit 0
    """
    from .config import get_neo4j_config
    from .neo4j_adapter import Neo4jGraphAdapter

    config = get_neo4j_config()
    uri = args.uri or config["uri"]
    user = args.user or config["user"]
    password = args.password or config["password"]

    adapter = None
    try:
        adapter = Neo4jGraphAdapter(uri=uri, user=user, password=password)
        count = adapter.node_count()
    except ImportError as exc:
        # Driver library not installed -> graceful degradation (non-zero exit).
        print(
            "Neo4j driver not installed. Enable the graph backend with:\n"
            "    pip install adl-lite[neo4j]",
            file=sys.stderr,
        )
        print(f"(detail: {exc})", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Neo4j connection FAILED: {exc}", file=sys.stderr)
        return 1
    finally:
        if adapter is not None:
            try:
                adapter.close()
            except Exception:
                logger.warning("Failed to close Neo4j adapter cleanly", exc_info=True)

    print("Neo4j connection OK")
    print(f"  URI:   {uri}")
    print(f"  Nodes: {count}")
    return 0


def _cmd_neo4j_check(args: argparse.Namespace) -> int:
    """Brief Neo4j connectivity health check (alias of `status` focused on liveness)."""
    from .config import get_neo4j_config
    from .neo4j_adapter import Neo4jGraphAdapter

    config = get_neo4j_config()
    uri = args.uri or config["uri"]
    user = args.user or config["user"]
    password = args.password or config["password"]

    adapter = None
    try:
        adapter = Neo4jGraphAdapter(uri=uri, user=user, password=password)
        ok = adapter.verify_connectivity()
    except ImportError as exc:
        print(
            "Neo4j driver not installed. Enable the graph backend with:\n"
            "    pip install adl-lite[neo4j]",
            file=sys.stderr,
        )
        print(f"(detail: {exc})", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Neo4j health check FAILED: {exc}", file=sys.stderr)
        return 1
    finally:
        if adapter is not None:
            try:
                adapter.close()
            except Exception:
                logger.warning("Failed to close Neo4j adapter cleanly", exc_info=True)

    if ok:
        print("Neo4j health check OK")
        return 0
    print("Neo4j health check FAILED: connectivity verification returned False", file=sys.stderr)
    return 1


def _cmd_neo4j_rebuild(args: argparse.Namespace) -> int:
    """Rebuild Neo4j graph from SQLite relations."""
    from .config import get_neo4j_config
    from .neo4j_adapter import Neo4jGraphAdapter

    config = get_neo4j_config()
    uri = args.uri or config["uri"]
    user = args.user or config["user"]
    password = args.password or config["password"]

    # Load relations from state or SQLite
    state_path = Path(args.state) if args.state else None
    relations: list[dict] = []

    if state_path and state_path.exists():
        import json

        data = json.loads(state_path.read_text(encoding="utf-8"))
        relations = data.get("relations", [])

    if not relations:
        # Try loading from WarmIndex SQLite
        from .memory import WarmIndex

        warm = WarmIndex()
        cursor = warm.conn.execute("SELECT source, predicate, target, confidence FROM relations")
        for row in cursor.fetchall():
            relations.append(
                {
                    "source": row["source"],
                    "predicate": row["predicate"],
                    "target": row["target"],
                    "confidence": row["confidence"],
                }
            )
        warm.conn.close()

    if not relations:
        print("No relations found to rebuild", file=sys.stderr)
        return 1

    try:
        adapter = Neo4jGraphAdapter(uri=uri, user=user, password=password)
        count = adapter.rebuild_from_relations(relations)
        print(f"Neo4j graph rebuilt: {count} edges created")
        adapter.close()
        return 0
    except Exception as exc:
        print(f"Neo4j rebuild FAILED: {exc}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------------------
# execute — Execution Attestation Layer (EAL, Phase 1)
# ---------------------------------------------------------------------------


def _load_ed25519_private_key(path: str):
    """Load an Ed25519 private key from PEM, or raw 32-byte seed as hex/base64."""
    import base64
    import binascii

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    raw = Path(path).read_bytes()
    try:
        return serialization.load_pem_private_key(raw, password=None)
    except ValueError:
        pass
    text = raw.decode("utf-8", errors="ignore").strip()
    for decode in (bytes.fromhex, base64.b64decode):
        try:
            seed = decode(text)
        except (ValueError, binascii.Error):
            continue
        if len(seed) == 32:
            return ed25519.Ed25519PrivateKey.from_private_bytes(seed)
    raise ValueError(f"unsupported Ed25519 private key format: {path}")


def _cmd_execute_record(args: argparse.Namespace) -> int:
    """Record a signed EXECUTE receipt into the capability's ExecutionLog."""
    from .evidence.execution_log import load_log, log_path_for

    try:
        doc = parse_file(args.file)
    except (ADLParseError, OSError, ValueError) as exc:
        print(f"record error: {exc}", file=sys.stderr)
        return 1
    try:
        key = _load_ed25519_private_key(args.key_file)
    except (ValueError, OSError) as exc:
        print(f"key error: {exc}", file=sys.stderr)
        return 1

    log = load_log(args.log_dir, doc.adl_id)
    if not log.verify_integrity():
        print(f"execution log integrity check FAILED for {doc.adl_id}", file=sys.stderr)
        return 1

    event = log.record(
        executor=args.actor,
        input_commitment=args.input_hash,
        output_commitment=args.output_hash,
        occurred_at=args.occurred_at,
        duration_ms=args.duration_ms,
        reasoning=args.reason or "",
        private_key=key,
        verification_method=args.verification_method,
    )
    path = log_path_for(args.log_dir, doc.adl_id)
    log.append_jsonl(path, event)

    if args.json:
        print(
            json.dumps(
                {
                    "execution_id": event.payload["execution_id"],
                    "capability": doc.adl_id,
                    "event_hash": event.hash,
                    "log_count": log.count,
                    "log_merkle_root": log.merkle_root(),
                    "log_file": str(path),
                },
                indent=2,
            )
        )
    else:
        print(
            f"recorded {event.payload['execution_id']} for {doc.adl_id} "
            f"(receipts={log.count}, root={log.merkle_root()[:12]}…)"
        )
    return 0


def _cmd_execute_anchor(args: argparse.Namespace) -> int:
    """Anchor the execution log Merkle root into the governance (consensus) chain."""
    from .evidence.execution_log import load_log

    log = load_log(args.log_dir, args.adl_id)
    if log.count == 0:
        print(f"no executions to anchor for {args.adl_id}", file=sys.stderr)
        return 1
    if not log.verify_integrity():
        print(f"execution log integrity check FAILED for {args.adl_id}", file=sys.stderr)
        return 1

    event = log.build_anchor_event(actor=args.actor, reasoning=args.reason or "")
    state_path = Path(args.state)
    engine = _load_engine(state_path)
    chain = engine.chains.get(args.adl_id)

    if args.json or chain is None:
        print(
            json.dumps(
                {
                    "event_type": event.event_type.value,
                    "concept_id": event.concept_id,
                    "payload": event.payload,
                    "appended": chain is not None,
                },
                indent=2,
            )
        )
        if chain is None:
            print(
                f"note: {args.adl_id} not in consensus state {state_path}; anchor NOT appended",
                file=sys.stderr,
            )
        return 0

    chain.append(event)
    _save_engine(engine, state_path)
    root = event.payload["log_merkle_root"]
    print(
        f"anchored {log.count} executions of {args.adl_id} (root={root[:12]}…) into consensus chain"
    )
    return 0


def _cmd_execute_log(args: argparse.Namespace) -> int:
    """List execution receipts, optionally verifying log integrity."""
    from .evidence.execution_log import load_log

    log = load_log(args.log_dir, args.adl_id)
    verified: bool | None = None
    if args.verify:
        # Axiom-level verification (proofs present, chain linkage valid).
        # Cryptographic LD-Proof verification requires a DID/key registry and
        # is performed separately via verify-anchor / key-registry tooling.
        verified = log.verify_integrity()

    if args.json:
        print(
            json.dumps(
                {
                    "capability": args.adl_id,
                    "count": log.count,
                    "log_merkle_root": log.merkle_root() or None,
                    "verified": verified,
                    "receipts": [
                        {
                            "execution_id": e.payload.get("execution_id"),
                            "executor": e.actor,
                            "occurred_at": e.payload.get("occurred_at"),
                            "input_commitment": e.payload.get("input_commitment"),
                            "output_commitment": e.payload.get("output_commitment"),
                            "assurance": e.payload.get("assurance"),
                            "hash": e.hash,
                        }
                        for e in log.receipts
                    ],
                },
                indent=2,
            )
        )
        return 0

    print(f"execution log: {args.adl_id} ({log.count} receipts)")
    for e in log.receipts:
        in_c = str(e.payload.get("input_commitment", ""))[:12]
        out_c = str(e.payload.get("output_commitment", ""))[:12]
        print(
            f"  {e.payload.get('execution_id')}  actor={e.actor}  "
            f"in={in_c}… out={out_c}…  assurance={e.payload.get('assurance')}"
        )
    if log.count:
        print(f"merkle root: {log.merkle_root()}")
    if verified is not None:
        print(f"integrity: {'OK' if verified else 'FAILED'}")
    return 0 if verified is not False else 1


# ---------------------------------------------------------------------------
# attest — ATTEST verdicts from independent replay (EAL, Phase 2)
# ---------------------------------------------------------------------------


def _cmd_attest_replay(args: argparse.Namespace) -> int:
    """Replay an execution receipt and record a signed ATTEST verdict."""
    from .evidence.attestation import AttestationValidator
    from .evidence.execution_log import load_log
    from .evidence.replay import ReplayHarness, append_attestation, build_attest_event

    try:
        doc = parse_file(args.file)
    except (ADLParseError, OSError, ValueError) as exc:
        print(f"attest error: {exc}", file=sys.stderr)
        return 1
    spec = doc.execution_spec
    if spec is None:
        print(f"attest error: {doc.adl_id} has no adl:execution spec block", file=sys.stderr)
        return 1

    log = load_log(args.log_dir, doc.adl_id)
    receipt = log.get_receipt(args.execution_id)
    if receipt is None:
        print(f"attest error: execution {args.execution_id} not found in log", file=sys.stderr)
        return 1

    try:
        key = _load_ed25519_private_key(args.key_file)
    except (ValueError, OSError) as exc:
        print(f"key error: {exc}", file=sys.stderr)
        return 1

    outcome = ReplayHarness(spec).replay_receipt(receipt, args.input_file)
    event = build_attest_event(
        capability_id=doc.adl_id,
        subject_receipt=receipt,
        outcome=outcome,
        actor=args.actor,
        scope=args.scope,
        evidence_ref=args.evidence_ref,
    )

    # Validator-side consistency check before committing the verdict.
    validator = AttestationValidator(execution_lookup=log)
    issues = validator.validate(event)
    hard = [i for i in issues if not i.startswith("pending:")]
    if hard:
        for issue in hard:
            print(f"attest warning: {issue}", file=sys.stderr)

    state_path = Path(args.state)
    engine = _load_engine(state_path)
    chain = engine.chains.get(doc.adl_id)

    if args.json or chain is None:
        print(
            json.dumps(
                {
                    "verdict": outcome.verdict,
                    "reason": outcome.reason,
                    "duration_ms": outcome.duration_ms,
                    "subject_execution": args.execution_id,
                    "appended": chain is not None,
                },
                indent=2,
            )
        )
        if chain is None:
            print(
                f"note: {doc.adl_id} not in consensus state {state_path}; verdict NOT appended",
                file=sys.stderr,
            )
        return 0

    append_attestation(chain, event, private_key=key, verification_method=None)
    _save_engine(engine, state_path)
    print(
        f"attest {outcome.verdict}: {args.execution_id} "
        f"({outcome.reason}; replay {outcome.duration_ms} ms)"
    )
    return 0 if outcome.verdict != "refute" else 2


def _cmd_attest_list(args: argparse.Namespace) -> int:
    """List ATTEST events on a consensus chain with refute-threshold status."""
    from .evidence.attestation import AttestationIndex, refute_status
    from .evidence.execution_log import load_log

    state_path = Path(args.state)
    engine = _load_engine(state_path)
    chain = engine.chains.get(args.adl_id)
    if chain is None:
        print(f"not registered in consensus state: {args.adl_id}", file=sys.stderr)
        return 1

    attest_events = [e for e in chain if e.event_type.value == "attest"]
    log = load_log(args.log_dir, args.adl_id)
    from .evidence.attestation import AttestationValidator

    index = AttestationIndex(chain.events, validator=AttestationValidator(execution_lookup=log))
    status = refute_status(chain, index)

    if args.json:
        print(
            json.dumps(
                {
                    "capability": args.adl_id,
                    "attestation_count": len(attest_events),
                    "refute_status": status,
                    "attestations": [
                        {
                            "actor": e.actor,
                            "verdict": e.payload.get("verdict"),
                            "method": e.payload.get("method"),
                            "subject_execution": e.payload.get("subject_execution"),
                            "scope": e.payload.get("scope"),
                            "timestamp": e.timestamp,
                        }
                        for e in attest_events
                    ],
                },
                indent=2,
            )
        )
        return 0

    print(f"attestations: {args.adl_id} ({len(attest_events)} events)")
    for e in attest_events:
        print(
            f"  {e.payload.get('verdict'):<12} by {e.actor} "
            f"(method={e.payload.get('method')}, subject={e.payload.get('subject_execution')})"
        )
    print(
        f"refute status: {status['refute_scopes']}/{status['threshold']} distinct scopes"
        + (" — DEPRECATE proposal warranted" if status["proposal"] else "")
    )
    return 0


# ----------------------------------------------------------------------
# EAL Phase 3: commit–reveal challenge protocol
# ----------------------------------------------------------------------


def _challenge_wallclock() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def _cmd_challenge_open(args: argparse.Namespace) -> int:
    """Open a commit–reveal challenge; the plaintext seed stays local (0600)."""
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from .evidence.challenge import (
        ChallengeManager,
        generate_seed,
        save_seed_stub,
        seed_commitment,
    )
    from .evidence.replay import append_attestation
    from .models import EventType

    try:
        doc = parse_file(args.file)
    except (ADLParseError, OSError, ValueError) as exc:
        print(f"challenge error: {exc}", file=sys.stderr)
        return 1

    state_path = Path(args.state)
    engine = _load_engine(state_path)
    chain = engine.chains.get(doc.adl_id)
    if chain is None:
        print(
            f"challenge error: {doc.adl_id} not registered in consensus state {state_path}",
            file=sys.stderr,
        )
        return 1

    try:
        key = _load_ed25519_private_key(args.key_file)
    except (ValueError, OSError) as exc:
        print(f"key error: {exc}", file=sys.stderr)
        return 1

    challenge_id = args.challenge_id or f"chl-{uuid4().hex[:16]}"
    manager = ChallengeManager()
    manager.apply_chain(chain)
    if challenge_id in manager.challenges:
        print(f"challenge error: {challenge_id} already exists on chain", file=sys.stderr)
        return 1

    seed = generate_seed()
    now = datetime.now(timezone.utc)
    deadline = now + timedelta(seconds=args.reveal_in_s)
    commitment = seed_commitment(seed)
    payload: dict = {
        "challenge_id": challenge_id,
        "phase": "open",
        "seed_commitment": commitment,
        "reveal_deadline": deadline.isoformat(),
        "response_window_s": args.response_window_s,
    }
    if args.target_executor:
        payload["target_executor"] = args.target_executor

    event = Event(
        concept_id=doc.adl_id,
        event_type=EventType.CHALLENGE,
        actor=args.actor,
        reasoning=args.reasoning or f"challenge {challenge_id} opened",
        payload=payload,
    )
    append_attestation(chain, event, private_key=key)

    stub_path = save_seed_stub(
        args.log_dir,
        challenge_id,
        seed=seed,
        seed_commitment_value=commitment,
        reveal_deadline=deadline.isoformat(),
        response_window_s=args.response_window_s,
        target_executor=args.target_executor,
    )
    _save_engine(engine, state_path)

    if args.json:
        print(
            json.dumps(
                {
                    "challenge_id": challenge_id,
                    "capability": doc.adl_id,
                    "seed_commitment": commitment,
                    "reveal_deadline": deadline.isoformat(),
                    "response_window_s": args.response_window_s,
                    "target_executor": args.target_executor,
                    "seed_stub": str(stub_path),
                },
                indent=2,
            )
        )
    else:
        print(f"challenge opened: {challenge_id} against {doc.adl_id}")
        print(f"  reveal deadline: {deadline.isoformat()} (in {args.reveal_in_s}s)")
        print(f"  response window: {args.response_window_s}s after reveal")
        print(f"  plaintext seed kept LOCAL at {stub_path} (0600) until reveal")
    return 0


def _cmd_challenge_reveal(args: argparse.Namespace) -> int:
    """Reveal the plaintext seed of an open challenge (before its deadline)."""
    from datetime import datetime, timezone

    from .evidence.challenge import (
        ChallengeManager,
        delete_seed_stub,
        load_seed_stub,
        seed_commitment,
    )
    from .evidence.replay import append_attestation
    from .models import EventType

    try:
        doc = parse_file(args.file)
    except (ADLParseError, OSError, ValueError) as exc:
        print(f"challenge error: {exc}", file=sys.stderr)
        return 1

    state_path = Path(args.state)
    engine = _load_engine(state_path)
    chain = engine.chains.get(doc.adl_id)
    if chain is None:
        print(
            f"challenge error: {doc.adl_id} not registered in consensus state {state_path}",
            file=sys.stderr,
        )
        return 1

    stub = load_seed_stub(args.log_dir, args.challenge_id)
    if stub is None:
        print(
            f"challenge error: no local seed stub for {args.challenge_id} under "
            f"{args.log_dir}/challenges/ — cannot reveal (challenge will lapse to void)",
            file=sys.stderr,
        )
        return 1
    seed = str(stub["seed"])
    if seed_commitment(seed) != stub.get("seed_commitment"):
        print(
            f"challenge error: local seed for {args.challenge_id} does not match its own "
            "commitment — stub corrupted, refusing to reveal",
            file=sys.stderr,
        )
        return 1

    manager = ChallengeManager()
    manager.apply_chain(chain)
    state = manager.challenges.get(args.challenge_id)
    if state is None:
        print(
            f"challenge error: {args.challenge_id} not found on chain",
            file=sys.stderr,
        )
        return 1
    if state.challenger != args.actor:
        print(
            f"challenge error: only the challenger ({state.challenger}) may reveal",
            file=sys.stderr,
        )
        return 1
    if state.phase != "open":
        print(
            f"challenge error: {args.challenge_id} is already {state.phase}",
            file=sys.stderr,
        )
        return 1
    if datetime.now(timezone.utc) > state.reveal_deadline:
        print(
            f"challenge error: reveal deadline {state.reveal_deadline.isoformat()} has passed; "
            "challenge will lapse to void",
            file=sys.stderr,
        )
        return 1

    try:
        key = _load_ed25519_private_key(args.key_file)
    except (ValueError, OSError) as exc:
        print(f"key error: {exc}", file=sys.stderr)
        return 1

    event = Event(
        concept_id=doc.adl_id,
        event_type=EventType.CHALLENGE,
        actor=args.actor,
        reasoning=f"challenge {args.challenge_id} revealed",
        payload={"challenge_id": args.challenge_id, "phase": "reveal", "seed": seed},
    )
    append_attestation(chain, event, private_key=key)
    _save_engine(engine, state_path)
    delete_seed_stub(args.log_dir, args.challenge_id)

    if args.json:
        print(
            json.dumps(
                {
                    "challenge_id": args.challenge_id,
                    "capability": doc.adl_id,
                    "seed": seed,
                    "revealed_at": _challenge_wallclock(),
                },
                indent=2,
            )
        )
    else:
        print(f"challenge revealed: {args.challenge_id}")
        print(f"  seed (now public): {seed}")
        print(f"  executor must answer within {state.response_window_s}s of the reveal")
    return 0


def _cmd_challenge_answer(args: argparse.Namespace) -> int:
    """Answer a revealed challenge with an output commitment."""
    import tempfile
    from datetime import datetime, timezone

    from .evidence.challenge import ChallengeManager
    from .evidence.replay import ReplayHarness, append_attestation, sha256_commitment
    from .models import EventType

    if not args.output_hash and not args.auto_run:
        print(
            "challenge error: provide --output-hash or --auto-run",
            file=sys.stderr,
        )
        return 1

    try:
        doc = parse_file(args.file)
    except (ADLParseError, OSError, ValueError) as exc:
        print(f"challenge error: {exc}", file=sys.stderr)
        return 1

    state_path = Path(args.state)
    engine = _load_engine(state_path)
    chain = engine.chains.get(doc.adl_id)
    if chain is None:
        print(
            f"challenge error: {doc.adl_id} not registered in consensus state {state_path}",
            file=sys.stderr,
        )
        return 1

    manager = ChallengeManager()
    manager.apply_chain(chain)
    state = manager.challenges.get(args.challenge_id)
    if state is None:
        print(
            f"challenge error: {args.challenge_id} not found on chain",
            file=sys.stderr,
        )
        return 1
    derived = manager.derived_phase(args.challenge_id, as_of=datetime.now(timezone.utc))
    if derived != "revealed":
        print(
            f"challenge error: {args.challenge_id} is {derived}, not awaiting an answer",
            file=sys.stderr,
        )
        return 1
    if state.target_executor is not None and args.actor != state.target_executor:
        print(
            f"challenge error: challenge targets {state.target_executor}, not {args.actor}",
            file=sys.stderr,
        )
        return 1

    if args.output_hash:
        output_commitment = args.output_hash
        duration_ms = None
    else:
        spec = doc.execution_spec
        if spec is None:
            print(
                f"challenge error: {doc.adl_id} has no adl:execution spec block; "
                "use --output-hash instead of --auto-run",
                file=sys.stderr,
            )
            return 1
        if not state.seed:
            print(
                f"challenge error: no revealed seed on chain for {args.challenge_id}",
                file=sys.stderr,
            )
            return 1
        # Convention: the revealed seed IS the challenge input.
        seed_file = Path(
            tempfile.NamedTemporaryFile(
                mode="w", suffix=".seed", prefix="adl-challenge-", delete=False
            ).name
        )
        seed_file.write_text(state.seed, encoding="utf-8")
        try:
            output, duration_ms = ReplayHarness(spec).run(seed_file)
        except Exception as exc:  # noqa: BLE001 — mapped to a clean CLI error
            print(f"challenge error: auto-run failed: {exc}", file=sys.stderr)
            return 1
        finally:
            seed_file.unlink(missing_ok=True)
        output_commitment = sha256_commitment(output)

    try:
        key = _load_ed25519_private_key(args.key_file)
    except (ValueError, OSError) as exc:
        print(f"key error: {exc}", file=sys.stderr)
        return 1

    event = Event(
        concept_id=doc.adl_id,
        event_type=EventType.CHALLENGE,
        actor=args.actor,
        reasoning=f"challenge {args.challenge_id} answered",
        payload={
            "challenge_id": args.challenge_id,
            "phase": "answer",
            "output_commitment": output_commitment,
        },
    )
    append_attestation(chain, event, private_key=key)
    _save_engine(engine, state_path)

    if args.json:
        print(
            json.dumps(
                {
                    "challenge_id": args.challenge_id,
                    "capability": doc.adl_id,
                    "output_commitment": output_commitment,
                    "auto_run": bool(args.auto_run),
                    "duration_ms": duration_ms,
                },
                indent=2,
            )
        )
    else:
        suffix = f" (auto-run {duration_ms} ms)" if duration_ms is not None else ""
        print(f"challenge answered: {args.challenge_id}{suffix}")
        print(f"  output commitment: {output_commitment}")
    return 0


def _cmd_challenge_status(args: argparse.Namespace) -> int:
    """Replay the challenge state machine and report derived phases + response rates."""
    from datetime import datetime, timezone

    from .evidence.challenge import ChallengeManager

    state_path = Path(args.state)
    engine = _load_engine(state_path)
    chain = engine.chains.get(args.adl_id)
    if chain is None:
        print(f"not registered in consensus state: {args.adl_id}", file=sys.stderr)
        return 1

    manager = ChallengeManager()
    issues = manager.apply_chain(chain)
    now = datetime.now(timezone.utc)

    rows = []
    for cid in sorted(manager.challenges):
        st = manager.challenges[cid]
        rows.append(
            {
                "challenge_id": cid,
                "derived_phase": manager.derived_phase(cid, as_of=now),
                "challenger": st.challenger,
                "target_executor": st.target_executor,
                "answer_actor": st.answer_actor,
                "reveal_deadline": st.reveal_deadline.isoformat(),
                "response_window_s": st.response_window_s,
                "void_reason": st.void_reason,
            }
        )
    metrics = manager.response_metrics(executor=args.executor, as_of=now)

    if args.json:
        print(
            json.dumps(
                {
                    "capability": args.adl_id,
                    "as_of": now.isoformat(),
                    "challenges": rows,
                    "response_metrics": metrics,
                    "issues": issues,
                },
                indent=2,
            )
        )
        return 0

    print(f"challenges: {args.adl_id} ({len(rows)} total, wall-clock {now.isoformat()})")
    for row in rows:
        target = row["target_executor"] or "any"
        print(
            f"  {row['challenge_id']:<22} {row['derived_phase']:<10} "
            f"challenger={row['challenger']} target={target}"
            + (f" void={row['void_reason']}" if row["void_reason"] else "")
        )
    overall = metrics["overall"]
    rate = overall["response_rate"]
    rate_str = f"{rate:.1%}" if rate is not None else "n/a (no resolved challenges)"
    scope = f"executor={args.executor}" if args.executor else "all executors"
    print(
        f"response rate ({scope}): {rate_str} "
        f"[answered={overall['answered']} timed_out={overall['timed_out']} "
        f"void={overall['void']} pending={overall['open'] + overall['revealed']}]"
    )
    for issue in issues:
        print(f"  issue: {issue}", file=sys.stderr)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="adl-lite",
        description="ADL Lite — parse, validate, store, and manage capability lifecycle consensus",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # NOTE: --strict-template is registered BOTH here (legacy position, kept for
    # backward compatibility — argparse only applies a subparser's flag default
    # when the attribute is not already set, so the root value survives) and on
    # the `validate` subparser (the documented, discoverable position:
    # `adl-lite validate --strict-template examples/*.md`).
    parser.add_argument(
        "--strict-template",
        action="store_true",
        help="Enforce strict L2 template validation on all parsed documents",
    )

    p_parse = sub.add_parser("parse", help="Parse an ADL Markdown file")
    p_parse.add_argument("file", help="Path to .md document")
    p_parse.add_argument(
        "-o",
        "--output",
        choices=("json", "text"),
        default="text",
        help="Output format (default: text)",
    )
    p_parse.set_defaults(func=_cmd_parse)

    p_validate = sub.add_parser("validate", help="Validate one or more ADL files")
    p_validate.add_argument("files", nargs="+", help="Paths to .md documents")
    p_validate.add_argument(
        "--strict",
        action="store_true",
        help="Reject unknown L3 relation predicates (ontology registry)",
    )
    p_validate.add_argument(
        "--strict-template",
        action="store_true",
        help="Enforce strict L2 template validation on all parsed documents",
    )
    p_validate.add_argument(
        "--shacl",
        action="store_true",
        default=None,
        help="Enable SHACL validation (auto-detected by default)",
    )
    p_validate.add_argument(
        "--no-shacl",
        action="store_true",
        default=None,
        help="Disable SHACL validation",
    )
    p_validate.set_defaults(func=_cmd_validate, strict=False)

    p_shacl = sub.add_parser("shacl", help="Run SHACL validation on ADL files")
    p_shacl.add_argument("files", nargs="+", help="ADL Markdown files to validate")
    p_shacl.set_defaults(func=_cmd_shacl)

    p_store = sub.add_parser("store", help="Store document in ADLMemory database")
    p_store.add_argument("file", help="Path to .md document")
    p_store.add_argument("--db", required=True, help="SQLite database path")
    p_store.set_defaults(func=_cmd_store)

    p_related = sub.add_parser("related", help="Find related capabilities via graph")
    p_related.add_argument("adl_id", help="Capability adl_id")
    p_related.add_argument("--db", required=True, help="SQLite database path")
    p_related.add_argument("--depth", type=int, default=1, help="Traversal depth")
    p_related.set_defaults(func=_cmd_related)

    p_ontology = sub.add_parser("ontology", help="Core ontology registry (YAML)")
    onto_sub = p_ontology.add_subparsers(dest="ontology_cmd", required=True)

    p_onto_val = onto_sub.add_parser(
        "validate",
        help="Load ontology YAML; optionally strict-validate ADL files",
    )
    p_onto_val.add_argument(
        "files",
        nargs="*",
        help="ADL .md paths (omit with no --examples/--aml for YAML-only check)",
    )
    p_onto_val.add_argument(
        "--ontology",
        default=None,
        help="Path to adl_core_ontology.yaml (default: packaged registry)",
    )
    p_onto_val.add_argument(
        "--examples",
        action="store_true",
        help="Also strict-validate all examples/*.md",
    )
    p_onto_val.add_argument(
        "--aml",
        action="store_true",
        help="Also strict-validate data/aml/concepts/*.md when present",
    )
    p_onto_val.set_defaults(func=_cmd_ontology_validate)

    p_onto_q = onto_sub.add_parser(
        "query",
        help="Introspect predicates, transitions, scopes (agent schema lookup)",
    )
    p_onto_q.add_argument(
        "--ontology",
        default=None,
        help="Path to adl_core_ontology.yaml (default: packaged registry)",
    )
    p_onto_q.add_argument(
        "--predicate",
        default=None,
        help="Filter to one L3 relation predicate",
    )
    p_onto_q.add_argument(
        "--from-status",
        default=None,
        dest="from_status",
        help="Filter transitions from this status",
    )
    p_onto_q.add_argument(
        "--to-status",
        default=None,
        dest="to_status",
        help="With --from-status, check if this target is allowed",
    )
    p_onto_q.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON (matches adl_ontology_query tool)",
    )
    p_onto_q.set_defaults(func=_cmd_ontology_query)

    p_consensus = sub.add_parser("consensus", help="Capability lifecycle consensus chain")
    cons_sub = p_consensus.add_subparsers(dest="consensus_cmd", required=True)

    p_reg = cons_sub.add_parser("register", help="Register capability in consensus engine")
    p_reg.add_argument("file", nargs="?", help="ADL file to register")
    p_reg.add_argument("--adl-id", help="Register by id without file")
    p_reg.add_argument(
        "--state",
        default=None,
        help="Consensus state JSON (default: adl_consensus.json)",
    )
    p_reg.set_defaults(func=_cmd_consensus_register)

    p_trans = cons_sub.add_parser("transition", help="Transition capability status")
    p_trans.add_argument("adl_id", help="Capability adl_id")
    p_trans.add_argument("--to", required=True, dest="to", help="Target status")
    p_trans.add_argument("--actor", required=True, help="Actor id")
    p_trans.add_argument("--reason", default="", help="Reason text")
    p_trans.add_argument("--state", default=None, help="Consensus state JSON path")
    p_trans.set_defaults(func=_cmd_consensus_transition)

    p_verify = cons_sub.add_parser("verify", help="Verify consensus chain integrity")
    p_verify.add_argument("adl_id", help="Capability adl_id")
    p_verify.add_argument("--state", default=None, help="Consensus state JSON path")
    p_verify.set_defaults(func=_cmd_consensus_verify)

    # -- adl-lite agent ... (M1b) ------------------------------------------
    p_agent = sub.add_parser("agent", help="Agent identity lifecycle (M1b)")
    agent_sub = p_agent.add_subparsers(dest="agent_cmd", required=True)

    p_ag_reg = agent_sub.add_parser("register", help="Register an agent identity")
    p_ag_reg.add_argument("--name", required=True, help="Agent display name")
    p_ag_reg.add_argument(
        "--role", required=True, choices=[r.value for r in AgentRole], help="Agent role"
    )
    p_ag_reg.add_argument("--model", default="", help="Preferred LLM model")
    p_ag_reg.add_argument("--capabilities", default="", help="Comma-separated capability tags")
    p_ag_reg.add_argument("--scope", default="public", help="Visibility scope")
    p_ag_reg.add_argument("--public-key", default=None, help="Base64 Ed25519 public key")
    p_ag_reg.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ag_reg.set_defaults(func=_cmd_agent_register)

    p_ag_att = agent_sub.add_parser("attest", help="Bind genesis signature/proof")
    p_ag_att.add_argument("did", help="Agent DID")
    p_ag_att.add_argument("--signature", required=True, help="Base64 Ed25519 signature")
    p_ag_att.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ag_att.set_defaults(func=_cmd_agent_attest)

    p_ag_val = agent_sub.add_parser("validate", help="Validate an agent identity")
    p_ag_val.add_argument("did", help="Agent DID to validate")
    p_ag_val.add_argument("--actor-did", required=True, help="Validating agent DID")
    p_ag_val.add_argument("--reason", default="", help="Validation rationale")
    p_ag_val.add_argument("--confidence", type=float, default=0.9, help="0..1")
    p_ag_val.add_argument("--signature", default="", help="Base64 signature (admin path)")
    p_ag_val.add_argument(
        "--admin",
        action="store_true",
        help="Trust-root admin attestation (P0-1; requires signature)",
    )
    p_ag_val.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ag_val.set_defaults(func=_cmd_agent_validate)

    p_ag_list = agent_sub.add_parser("list", help="List registered agents")
    p_ag_list.add_argument("--scope", default=None, help="Filter by scope")
    p_ag_list.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ag_list.set_defaults(func=_cmd_agent_list)

    p_ag_show = agent_sub.add_parser("show", help="Show an agent profile")
    p_ag_show.add_argument("did", help="Agent DID")
    p_ag_show.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ag_show.set_defaults(func=_cmd_agent_show)

    p_ag_dep = agent_sub.add_parser("deprecate", help="Decommission an agent")
    p_ag_dep.add_argument("did", help="Agent DID")
    p_ag_dep.add_argument("--actor", required=True, help="Actor DID (owner or admin)")
    p_ag_dep.add_argument("--reason", default="", help="Reason text")
    p_ag_dep.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ag_dep.set_defaults(func=_cmd_agent_deprecate)

    # M4: reputation + trust-check.
    p_ag_rep = agent_sub.add_parser("reputation", help="Weak-signal reputation score (M4)")
    p_ag_rep.add_argument("did", help="Agent DID")
    p_ag_rep.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ag_rep.set_defaults(func=_cmd_agent_reputation)

    p_ag_tc = agent_sub.add_parser("trust-check", help="Run trust model B1-B4 (M4)")
    p_ag_tc.add_argument("did", help="Discovery chain adl_id")
    p_ag_tc.add_argument(
        "--diversity", action="store_true", help="Activate B4 with did:web org diversity"
    )
    p_ag_tc.add_argument(
        "--min-reputation", type=float, default=0.0, help="Reputation floor (0.0 = disabled)"
    )
    p_ag_tc.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ag_tc.set_defaults(func=_cmd_agent_trust_check)

    # -- adl-lite task ... (M2) -------------------------------------------
    p_task = sub.add_parser("task", help="Task lifecycle (M2)")
    task_sub = p_task.add_subparsers(dest="task_cmd", required=True)

    p_tk_create = task_sub.add_parser("create", help="Create a task chain")
    p_tk_create.add_argument("objective", help="Task objective")
    p_tk_create.add_argument("--capabilities", default="", help="Comma-separated capability tags")
    p_tk_create.add_argument("--created-by", default="planner", help="Creator actor")
    p_tk_create.add_argument("--priority", type=int, default=0, help="Higher = sooner")
    p_tk_create.add_argument("--scope", default="public", help="Visibility scope")
    p_tk_create.add_argument("--state", default=None, help="Consensus state JSON path")
    p_tk_create.set_defaults(func=_cmd_task_create)

    p_tk_claim = task_sub.add_parser("claim", help="Claim a task")
    p_tk_claim.add_argument("task_id", help="Task id")
    p_tk_claim.add_argument("--agent-did", required=True, help="Claiming agent DID")
    p_tk_claim.add_argument("--state", default=None, help="Consensus state JSON path")
    p_tk_claim.set_defaults(func=_cmd_task_claim)

    p_tk_submit = task_sub.add_parser("submit", help="Submit a task result")
    p_tk_submit.add_argument("task_id", help="Task id")
    p_tk_submit.add_argument("--agent-did", required=True, help="Submitting agent DID")
    p_tk_submit.add_argument("--result-ref", required=True, help="Produced capability adl_id")
    p_tk_submit.add_argument("--summary", default="", help="Result summary")
    p_tk_submit.add_argument("--confidence", type=float, default=0.5, help="0..1")
    p_tk_submit.add_argument("--state", default=None, help="Consensus state JSON path")
    p_tk_submit.set_defaults(func=_cmd_task_submit)

    p_tk_val = task_sub.add_parser("validate", help="Accept/reject a submission")
    p_tk_val.add_argument("task_id", help="Task id")
    p_tk_val.add_argument("--validator-did", required=True, help="Validating agent DID")
    p_tk_val.add_argument(
        "--accept/--reject",
        dest="accept",
        action="store_true",
        default=False,
        help="Accept (default: reject)",
    )
    p_tk_val.add_argument("--confidence", type=float, default=0.8, help="0..1")
    p_tk_val.add_argument("--critique", default="", help="Review note")
    p_tk_val.add_argument("--state", default=None, help="Consensus state JSON path")
    p_tk_val.set_defaults(func=_cmd_task_validate)

    p_tk_close = task_sub.add_parser("close", help="Close a task")
    p_tk_close.add_argument("task_id", help="Task id")
    p_tk_close.add_argument(
        "--outcome", required=True, choices=["accepted", "rejected", "cancelled"]
    )
    p_tk_close.add_argument("--actor", required=True, help="Closing actor")
    p_tk_close.add_argument("--reason", default="", help="Reason text")
    p_tk_close.add_argument("--state", default=None, help="Consensus state JSON path")
    p_tk_close.set_defaults(func=_cmd_task_close)

    p_tk_list = task_sub.add_parser("list", help="List tasks")
    p_tk_list.add_argument("--status", default=None, help="Filter by status")
    p_tk_list.add_argument("--state", default=None, help="Consensus state JSON path")
    p_tk_list.set_defaults(func=_cmd_task_list)

    p_tk_show = task_sub.add_parser("show", help="Show a task")
    p_tk_show.add_argument("task_id", help="Task id")
    p_tk_show.add_argument("--state", default=None, help="Consensus state JSON path")
    p_tk_show.set_defaults(func=_cmd_task_show)

    p_anchor = sub.add_parser("anchor", help="Compute transparency anchor over consensus chains")
    p_anchor.add_argument("--state", default=None, help="Consensus state JSON path")
    p_anchor.add_argument("--output", default="ANCHOR.md", help="Anchor file path")
    p_anchor.add_argument("--merkle", action="store_true", help="Use Merkle tree root anchor")
    p_anchor.add_argument(
        "--proofs-dir",
        default=None,
        help="Directory to write per-chain inclusion proofs (Merkle only)",
    )
    p_anchor.set_defaults(func=_cmd_anchor)

    p_verify_anchor = sub.add_parser("verify-anchor", help="Verify transparency anchor")
    p_verify_anchor.add_argument("--file", default="ANCHOR.md", help="Anchor file path")
    p_verify_anchor.add_argument("--commit", default=None, help="Git commit hash")
    p_verify_anchor.add_argument("--state", default=None, help="Consensus state JSON path")
    p_verify_anchor.set_defaults(func=_cmd_verify_anchor)

    p_verify_inclusion = sub.add_parser("verify-inclusion", help="Verify a Merkle inclusion proof")
    p_verify_inclusion.add_argument("adl_id", help="Capability adl_id")
    p_verify_inclusion.add_argument("--proof", required=True, help="Path to proof JSON file")
    p_verify_inclusion.add_argument("--anchor", default="ANCHOR.md", help="Anchor file path")
    p_verify_inclusion.add_argument("--state", default=None, help="Consensus state JSON path")
    p_verify_inclusion.set_defaults(func=_cmd_verify_inclusion)

    p_verify_batch = sub.add_parser(
        "verify-batch", help="Batch verify chains using Merkle inclusion proofs"
    )
    p_verify_batch.add_argument("--anchor", default="ANCHOR.md", help="Anchor file path")
    p_verify_batch.add_argument(
        "--proofs-dir", default=None, help="Directory containing .proof.json files"
    )
    p_verify_batch.add_argument("--state", default=None, help="Consensus state JSON path")
    p_verify_batch.set_defaults(func=_cmd_verify_batch)

    p_neo4j = sub.add_parser("neo4j", help="Neo4j graph backend management")
    p_neo4j_sub = p_neo4j.add_subparsers(
        dest="neo4j_command", required=True, help="Neo4j sub-command"
    )

    p_neo4j_status = p_neo4j_sub.add_parser(
        "status", help="Check Neo4j connection status and node count"
    )
    p_neo4j_status.add_argument("--uri", default=None, help="Neo4j connection URI (overrides env)")
    p_neo4j_status.add_argument("--user", default=None, help="Neo4j username (overrides env)")
    p_neo4j_status.add_argument("--password", default=None, help="Neo4j password (overrides env)")
    p_neo4j_status.set_defaults(func=_cmd_neo4j_status)

    p_neo4j_check = p_neo4j_sub.add_parser(
        "check", help="Brief Neo4j connectivity health check (liveness)"
    )
    p_neo4j_check.add_argument("--uri", default=None, help="Neo4j connection URI (overrides env)")
    p_neo4j_check.add_argument("--user", default=None, help="Neo4j username (overrides env)")
    p_neo4j_check.add_argument("--password", default=None, help="Neo4j password (overrides env)")
    p_neo4j_check.set_defaults(func=_cmd_neo4j_check)

    p_neo4j_rebuild = p_neo4j_sub.add_parser(
        "rebuild", help="Rebuild Neo4j graph from SQLite relations"
    )
    p_neo4j_rebuild.add_argument("--state", default=None, help="Consensus state JSON path")
    p_neo4j_rebuild.add_argument("--uri", default=None, help="Neo4j connection URI (overrides env)")
    p_neo4j_rebuild.add_argument("--user", default=None, help="Neo4j username (overrides env)")
    p_neo4j_rebuild.add_argument("--password", default=None, help="Neo4j password (overrides env)")
    p_neo4j_rebuild.set_defaults(func=_cmd_neo4j_rebuild)

    p_normalize = sub.add_parser(
        "normalize",
        help="LLM-driven canonicalization of near-duplicate concepts",
    )
    p_normalize.add_argument(
        "--input-dir",
        required=True,
        help="Directory of ADL Markdown files to canonicalize",
    )
    p_normalize.add_argument(
        "--threshold",
        type=float,
        default=0.92,
        help="Cosine similarity threshold for clustering (default: 0.92)",
    )
    p_normalize.add_argument(
        "--llm-provider",
        choices=["mock", "openai"],
        default="mock",
        help="LLM provider for proposals (default: mock)",
    )
    p_normalize.add_argument(
        "--llm-model",
        default="gpt-4o-mini",
        help="Model name when using --llm-provider=openai",
    )
    p_normalize.add_argument(
        "--execute",
        action="store_true",
        help="Actually execute generated actions (default is dry-run)",
    )
    p_normalize.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output",
    )
    p_normalize.set_defaults(func=_cmd_normalize)

    p_execute = sub.add_parser(
        "execute",
        help="Execution Attestation Layer (EAL): record, anchor, and inspect executions",
    )
    exec_sub = p_execute.add_subparsers(dest="execute_cmd", required=True)

    p_exec_rec = exec_sub.add_parser("record", help="Record a signed execution receipt")
    p_exec_rec.add_argument("file", help="ADL Markdown file of the capability")
    p_exec_rec.add_argument(
        "--log-dir",
        default="adl_execution_logs",
        help="Execution log directory (default: adl_execution_logs)",
    )
    p_exec_rec.add_argument("--actor", required=True, help="Executor id (DID or agent name)")
    p_exec_rec.add_argument(
        "--key-file",
        required=True,
        help="Ed25519 private key file (PEM, or raw 32-byte seed as hex/base64)",
    )
    p_exec_rec.add_argument("--input-hash", required=True, help="sha256 input commitment")
    p_exec_rec.add_argument("--output-hash", required=True, help="sha256 output commitment")
    p_exec_rec.add_argument("--occurred-at", default=None, help="ISO timestamp of the execution")
    p_exec_rec.add_argument("--duration-ms", type=int, default=None)
    p_exec_rec.add_argument("--reason", default="")
    p_exec_rec.add_argument(
        "--verification-method",
        default=None,
        help="DID URL for the LD-Proof verificationMethod",
    )
    p_exec_rec.add_argument("--json", action="store_true", help="Emit JSON output")
    p_exec_rec.set_defaults(func=_cmd_execute_record)

    p_exec_anchor = exec_sub.add_parser(
        "anchor", help="Anchor the execution log Merkle root into the governance chain"
    )
    p_exec_anchor.add_argument("adl_id", help="Capability adl_id")
    p_exec_anchor.add_argument("--log-dir", default="adl_execution_logs")
    p_exec_anchor.add_argument("--actor", required=True, help="Anchor author id")
    p_exec_anchor.add_argument("--reason", default="")
    p_exec_anchor.add_argument("--state", default=None, help="Consensus state JSON path")
    p_exec_anchor.add_argument("--json", action="store_true", help="Emit JSON output")
    p_exec_anchor.set_defaults(func=_cmd_execute_anchor)

    p_exec_log = exec_sub.add_parser("log", help="List execution receipts")
    p_exec_log.add_argument("adl_id", help="Capability adl_id")
    p_exec_log.add_argument("--log-dir", default="adl_execution_logs")
    p_exec_log.add_argument(
        "--verify", action="store_true", help="Verify log integrity (axioms 1–15)"
    )
    p_exec_log.add_argument("--json", action="store_true", help="Emit JSON output")
    p_exec_log.set_defaults(func=_cmd_execute_log)

    p_attest = sub.add_parser(
        "attest",
        help="Attest to execution receipts via independent replay (EAL Phase 2)",
    )
    attest_sub = p_attest.add_subparsers(dest="attest_cmd", required=True)

    p_att_replay = attest_sub.add_parser(
        "replay", help="Replay a receipt and record a signed ATTEST verdict"
    )
    p_att_replay.add_argument("file", help="ADL Markdown file of the capability")
    p_att_replay.add_argument("--execution-id", required=True, help="Receipt execution_id")
    p_att_replay.add_argument("--input-file", required=True, help="Raw input for replay")
    p_att_replay.add_argument("--log-dir", default="adl_execution_logs")
    p_att_replay.add_argument("--actor", required=True, help="Attester id (DID or agent name)")
    p_att_replay.add_argument("--key-file", required=True, help="Ed25519 private key file")
    p_att_replay.add_argument(
        "--scope",
        default=None,
        help="Self-declared organizational scope for diversity counting",
    )
    p_att_replay.add_argument("--evidence-ref", default=None, help="URI of replay evidence bundle")
    p_att_replay.add_argument("--state", default=None, help="Consensus state JSON path")
    p_att_replay.add_argument("--json", action="store_true", help="Emit JSON output")
    p_att_replay.set_defaults(func=_cmd_attest_replay)

    p_att_list = attest_sub.add_parser(
        "list", help="List attestations with refute-threshold status"
    )
    p_att_list.add_argument("adl_id", help="Capability adl_id")
    p_att_list.add_argument("--log-dir", default="adl_execution_logs")
    p_att_list.add_argument("--state", default=None, help="Consensus state JSON path")
    p_att_list.add_argument("--json", action="store_true", help="Emit JSON output")
    p_att_list.set_defaults(func=_cmd_attest_list)

    p_challenge = sub.add_parser(
        "challenge",
        help="Commit–reveal challenges against cached answers (EAL Phase 3)",
    )
    chal_sub = p_challenge.add_subparsers(dest="challenge_cmd", required=True)

    p_ch_open = chal_sub.add_parser(
        "open", help="Open a challenge; plaintext seed stays local (0600) until reveal"
    )
    p_ch_open.add_argument("file", help="ADL Markdown file of the capability")
    p_ch_open.add_argument("--actor", required=True, help="Challenger id")
    p_ch_open.add_argument("--key-file", required=True, help="Ed25519 private key file")
    p_ch_open.add_argument("--challenge-id", default=None, help="Explicit challenge id")
    p_ch_open.add_argument(
        "--target-executor", default=None, help="Restrict answers to this executor"
    )
    p_ch_open.add_argument(
        "--reveal-in-s",
        type=float,
        default=300.0,
        help="Seconds until the reveal deadline (default 300)",
    )
    p_ch_open.add_argument(
        "--response-window-s",
        type=float,
        default=60.0,
        help="Seconds the executor has to answer after reveal (default 60)",
    )
    p_ch_open.add_argument("--reasoning", default="", help="Recorded reasoning")
    p_ch_open.add_argument("--log-dir", default="adl_execution_logs")
    p_ch_open.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ch_open.add_argument("--json", action="store_true", help="Emit JSON output")
    p_ch_open.set_defaults(func=_cmd_challenge_open)

    p_ch_reveal = chal_sub.add_parser(
        "reveal", help="Reveal the plaintext seed before the deadline"
    )
    p_ch_reveal.add_argument("file", help="ADL Markdown file of the capability")
    p_ch_reveal.add_argument("--challenge-id", required=True, help="Challenge id")
    p_ch_reveal.add_argument("--actor", required=True, help="Challenger id")
    p_ch_reveal.add_argument("--key-file", required=True, help="Ed25519 private key file")
    p_ch_reveal.add_argument("--log-dir", default="adl_execution_logs")
    p_ch_reveal.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ch_reveal.add_argument("--json", action="store_true", help="Emit JSON output")
    p_ch_reveal.set_defaults(func=_cmd_challenge_reveal)

    p_ch_answer = chal_sub.add_parser(
        "answer", help="Answer a revealed challenge with an output commitment"
    )
    p_ch_answer.add_argument("file", help="ADL Markdown file of the capability")
    p_ch_answer.add_argument("--challenge-id", required=True, help="Challenge id")
    p_ch_answer.add_argument("--actor", required=True, help="Executor id")
    p_ch_answer.add_argument("--key-file", required=True, help="Ed25519 private key file")
    p_ch_answer.add_argument(
        "--output-hash", default=None, help="Precomputed output commitment (sha256:<hex>)"
    )
    p_ch_answer.add_argument(
        "--auto-run",
        action="store_true",
        help="Run the capability spec on the revealed seed and commit its output",
    )
    p_ch_answer.add_argument("--log-dir", default="adl_execution_logs")
    p_ch_answer.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ch_answer.add_argument("--json", action="store_true", help="Emit JSON output")
    p_ch_answer.set_defaults(func=_cmd_challenge_answer)

    p_ch_status = chal_sub.add_parser(
        "status", help="Derived challenge phases and response-rate metrics"
    )
    p_ch_status.add_argument("adl_id", help="Capability adl_id")
    p_ch_status.add_argument("--executor", default=None, help="Filter metrics to one executor")
    p_ch_status.add_argument("--state", default=None, help="Consensus state JSON path")
    p_ch_status.add_argument("--json", action="store_true", help="Emit JSON output")
    p_ch_status.set_defaults(func=_cmd_challenge_status)

    p_mcp = sub.add_parser(
        "mcp",
        help="Start the MCP tool server (requires the [mcp] extra)",
    )
    p_mcp.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="Transport mode (default: stdio)",
    )
    p_mcp.add_argument(
        "--state-path",
        default=None,
        help="Path to consensus state JSON file (default: .adl/state.json)",
    )
    p_mcp.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port for streamable-http transport (default: 8000)",
    )
    p_mcp.set_defaults(func=_cmd_mcp)

    # -- adl-lite run / approve (M3 thin runtime) -------------------------
    p_run = sub.add_parser("run", help="Run one agent runtime loop (M3, single-process)")
    p_run.add_argument(
        "--role",
        default="discoverer",
        choices=["discoverer", "reviewer", "skeptic", "merger", "librarian"],
        help="Agent role (default: discoverer)",
    )
    p_run.add_argument("--name", default=None, help="Agent display name")
    p_run.add_argument("--did", default=None, help="Agent DID (reuse existing profile)")
    p_run.add_argument("--input", default=None, help="Input ADL material path (input_ref)")
    p_run.add_argument("--objective", default=None, help="Task objective text")
    p_run.add_argument(
        "--capabilities", default=None, help="Comma-separated capability tags (ontology predicates)"
    )
    p_run.add_argument("--lease-ttl", type=float, default=300.0, help="Lease TTL seconds")
    p_run.add_argument("--timeout", type=float, default=30.0, help="Wait timeout seconds")
    p_run.add_argument("--state", default=None, help="Consensus state JSON path")
    p_run.set_defaults(func=_cmd_runtime_run)

    p_approve = sub.add_parser("approve", help="Approve a pending human checkpoint (M3)")
    p_approve.add_argument("task_id", help="Task id, or 'all' for every pending checkpoint")
    p_approve.add_argument("--reject", action="store_true", help="Reject instead of approve")
    p_approve.set_defaults(func=_cmd_runtime_approve)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if hasattr(args, "state") and getattr(args, "state", None) is None:
        args.state = str(_default_state_path(None))

    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
