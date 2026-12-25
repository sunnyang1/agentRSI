"""ADL Lite — event-first capability-lifecycle registry.

Public API (see AGENTS.md). All symbols below are importable from light
core dependencies only; heavy optional extras (``faiss``,
``sentence-transformers``, ``rdflib``/``pyshacl``, ``neo4j``) are imported
lazily inside their modules. ``tools``/``api``/``cli``/``mcp_server`` are
deliberately NOT imported here (they pull in FastAPI / MCP).
"""

from __future__ import annotations

__version__ = "0.9.0-alpha.maat-dev"

from .action_executor import ActionExecutor  # noqa: F401
from .agents.identity import chain_kind  # noqa: F401
from .did_resolver import (  # noqa: F401
    DIDDocument,
    DIDResolver,
    VerificationMethod,
    create_did_key,
    is_did,
    resolve_did,
    resolve_did_key,
    resolve_did_web,
    verify_did_signature,
)
from .events.calibration import (  # noqa: F401
    CalibrationProfile,
    MARGINCalibrator,
    aggregated_confidence,
    calibrated_confidence,
)
from .events.consensus import ConsensusEngine, ForkManager, ForkResolution  # noqa: F401
from .events.crdt import CRDTState, StatusOrder, merge_event_chains  # noqa: F401
from .evidence.attestation import (  # noqa: F401
    AttestationIndex,
    AttestationValidator,
    attested_confidence,
    capability_backed,
    feed_calibrator,
    refute_status,
)
from .evidence.execution_log import ExecutionLog  # noqa: F401
from .evidence.merkle import MerkleProof, MerkleTree, compute_chain_merkle_root  # noqa: F401
from .evidence.replay import (  # noqa: F401
    ReplayHarness,
    append_attestation,
    build_attest_event,
    sha256_commitment,
)
from .exceptions import (  # noqa: F401
    ADLConfigError,
    ADLConsensusError,
    ADLError,
    ADLMemoryError,
    ADLOntologyError,
    ADLTemplateError,
    ADLValidationError,
)
from .interchange.jsonld_export import export_jsonld  # noqa: F401
from .interchange.owl_export import export_owl  # noqa: F401
from .interchange.owl_import import parse_owl_rdfxml, parse_owl_turtle  # noqa: F401
from .interchange.rdfstar_export import document_to_rdfstar_turtle, sparqlstar_query_template  # noqa: F401
from .interchange.shacl_validation import validate_adl_document  # noqa: F401

# Deployment switch (RG3/RG5): when ADLRSI_KERNEL_AUTHORITATIVE=1, plain
# Python task registries refuse authoritative writes. No-op by default.
from .kernel_authority import enforce_authoritative_writes  # noqa: E402
from .key_registry import GitSignatureVerifier, KeyRegistry, TransparencyAnchor  # noqa: F401
from .l2_template import L2Template, L2TemplateValidator  # noqa: F401
from .ld_proof import create_event_proof, sign_event, verify_event_proof  # noqa: F401
from .logging_config import get_logger  # noqa: F401
from .memory import ADLMemory, HotIndex, WarmIndex  # noqa: F401
from .models import (  # noqa: F401
    ActionDef,
    ActionExecStatus,
    ADLActionBlock,
    ADLDocument,
    ADLEvidenceBlock,
    ADLExecutionBlock,
    ADLExecutionInvocation,
    ADLExecutionTestVector,
    ADLFormalSealBlock,
    ADLFrontMatter,
    ADLRelationBlock,
    ADLType,
    Comparator,
    ConceptSkeleton,
    DiscoveryStatus,
    Event,
    EventChain,
    EventType,
    EvidenceType,
    ExecutionEntry,
    MechanismType,
    PreconditionRule,
)
from .ontology import OntologyManager  # noqa: F401
from .parser import (  # noqa: F401
    ADLParseError,
    ADLParser,
    extract_wiki_links,
    parse_file,
    parse_text,
)
from .relation_validator import RelationValidator  # noqa: F401
from .retrieval.canonicalization import (  # noqa: F401
    CanonicalizationEngine,
    LLMBackend,
    OpenAILLMBackend,
)
from .retrieval.embeddings import EmbeddingBackend, OpenAIBackend, SentenceTransformerBackend  # noqa: F401
from .retrieval.near_duplicate import (  # noqa: F401
    check_near_duplicate,
    check_near_duplicate_embedding,
    suggest_merge,
)
from .retrieval.vector_index import VectorIndex  # noqa: F401
from .validator import ADLValidator  # noqa: F401

enforce_authoritative_writes()

__all__ = [
    "ActionDef",
    "ActionExecStatus",
    "ActionExecutor",
    "ADLActionBlock",
    "ADLConfigError",
    "ADLConsensusError",
    "ADLDocument",
    "ADLError",
    "ADLEvidenceBlock",
    "ADLExecutionBlock",
    "ADLExecutionInvocation",
    "ADLExecutionTestVector",
    "ADLFormalSealBlock",
    "ADLFrontMatter",
    "ADLMemory",
    "ADLMemoryError",
    "ADLOntologyError",
    "ADLParser",
    "ADLParseError",
    "ADLRelationBlock",
    "ADLTemplateError",
    "ADLType",
    "ADLValidationError",
    "ADLValidator",
    "aggregated_confidence",
    "append_attestation",
    "attested_confidence",
    "AttestationIndex",
    "AttestationValidator",
    "build_attest_event",
    "calibrated_confidence",
    "CalibrationProfile",
    "CanonicalizationEngine",
    "capability_backed",
    "chain_kind",
    "check_near_duplicate",
    "check_near_duplicate_embedding",
    "Comparator",
    "compute_chain_merkle_root",
    "ConceptSkeleton",
    "ConsensusEngine",
    "CRDTState",
    "create_did_key",
    "create_event_proof",
    "DIDDocument",
    "DIDResolver",
    "DiscoveryStatus",
    "document_to_rdfstar_turtle",
    "EmbeddingBackend",
    "Event",
    "EventChain",
    "EventType",
    "EvidenceType",
    "ExecutionEntry",
    "ExecutionLog",
    "export_jsonld",
    "export_owl",
    "extract_wiki_links",
    "feed_calibrator",
    "ForkManager",
    "ForkResolution",
    "get_logger",
    "GitSignatureVerifier",
    "HotIndex",
    "is_did",
    "KeyRegistry",
    "L2Template",
    "L2TemplateValidator",
    "LLMBackend",
    "MARGINCalibrator",
    "MechanismType",
    "merge_event_chains",
    "MerkleProof",
    "MerkleTree",
    "OntologyManager",
    "OpenAIBackend",
    "OpenAILLMBackend",
    "parse_file",
    "parse_owl_rdfxml",
    "parse_owl_turtle",
    "parse_text",
    "PreconditionRule",
    "refute_status",
    "RelationValidator",
    "ReplayHarness",
    "resolve_did",
    "resolve_did_key",
    "resolve_did_web",
    "SentenceTransformerBackend",
    "sha256_commitment",
    "sign_event",
    "sparqlstar_query_template",
    "StatusOrder",
    "suggest_merge",
    "TransparencyAnchor",
    "validate_adl_document",
    "VectorIndex",
    "VerificationMethod",
    "verify_did_signature",
    "verify_event_proof",
    "WarmIndex",
    "__version__",
]
