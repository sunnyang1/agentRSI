"""ADL Lite core data models."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, field_validator

from .events.chain import (
    _ACTION_EVENT_TYPES as _ACTION_EVENT_TYPES,
    _CHALLENGE_PHASE_REQUIRED_FIELDS as _CHALLENGE_PHASE_REQUIRED_FIELDS,
    _CHALLENGE_PHASES as _CHALLENGE_PHASES,
    _EAL_PROOF_REQUIRED_TYPES as _EAL_PROOF_REQUIRED_TYPES,
    _EAL_REQUIRED_PAYLOAD_FIELDS as _EAL_REQUIRED_PAYLOAD_FIELDS,
    _INCREMENTAL_VERIFY_MIN_LEN as _INCREMENTAL_VERIFY_MIN_LEN,
    DiscoveryStatus as DiscoveryStatus,
    EventChain as EventChain,
    _attest_verdict_consistent as _attest_verdict_consistent,
    _challenge_payload_well_formed as _challenge_payload_well_formed,
    _eal13_missing_fields as _eal13_missing_fields,
    _eal14_missing_proof as _eal14_missing_proof,
    _eal15_violated as _eal15_violated,
)
from .events.event_hot import (
    CANON_VERSION as CANON_VERSION,
    Event as Event,
    EventType as EventType,
    FrozenDict as FrozenDict,
    FrozenList as FrozenList,
    _freeze_value as _freeze_value,
    _round_floats as _round_floats,
)

_RE_WIKI_LINK = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]")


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
