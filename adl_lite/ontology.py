"""ADL Lite — Core ontology registry (local minimal copy)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from .exceptions import ADLOntologyError

_DEFAULT_ONTOLOGY_PATH = Path(__file__).resolve().parent / "adl_core_ontology.yaml"


class OntologyManager:
    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path else _DEFAULT_ONTOLOGY_PATH
        self._data: dict[str, Any] = self._load(self._path)

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        if not path.is_file():
            raise ADLOntologyError(f"Core ontology not found: {path}")
        with path.open(encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        if not isinstance(data, dict):
            raise ADLOntologyError(f"Invalid ontology YAML (expected mapping): {path}")
        return data

    @property
    def path(self) -> Path:
        return self._path

    @property
    def version(self) -> str:
        return str(self._data.get("version", ""))

    def list_predicates(self) -> list[str]:
        predicates = self._data.get("predicates", {})
        return sorted(predicates.keys())

    def allowed_transitions(self, status: str) -> list[str]:
        graph = self._data.get("status_transitions", {})
        targets = graph.get(status, [])
        return list(targets)

    def is_valid_transition(self, from_status: str, to_status: str) -> bool:
        return to_status in self.allowed_transitions(from_status)

    def status_transition_graph(self) -> dict[str, list[str]]:
        graph = self._data.get("status_transitions", {})
        return {status: list(targets) for status, targets in graph.items()}

    def allowed_mapping_types(self, predicate: str) -> list[str]:
        predicates = self._data.get("predicates", {})
        entry = predicates.get(predicate, {})
        return list(entry.get("allowed_mapping_types", []))

    def validate_mapping_type(self, predicate: str, mapping_type: str | None) -> bool:
        if mapping_type is None:
            return False
        allowed = self.allowed_mapping_types(predicate)
        if not allowed:
            return True
        return mapping_type in allowed

    def scope_prefixes(self) -> list[str]:
        scopes = self._data.get("scopes", {})
        prefixes = scopes.get("prefixes", [])
        return list(prefixes)

    def validate_predicate(self, name: str) -> bool:
        predicates = self._data.get("predicates", {})
        return name in predicates

    def list_classes(self) -> list[str]:
        classes = self._data.get("classes", {})
        return sorted(classes.keys())

    def list_actions(self) -> list[str]:
        actions = self._data.get("actions", {})
        return sorted(actions.keys())

    def get_action_def(self, name: str) -> dict[str, Any] | None:
        actions: dict[str, Any] = self._data.get("actions", {})
        return actions.get(name)

    def min_distinct_validators(self) -> int:
        cfg = self._data.get("collusion_resistance", {})
        value = cfg.get("min_distinct_validators", 1)
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return 1

    def attestation_policy(self) -> dict[str, Any]:
        return dict(self._data.get("attestation", {}))

    def min_distinct_scopes(self) -> int:
        value = self.attestation_policy().get("min_distinct_scopes", 2)
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return 2

    def evidence_factor_unbacked(self) -> float:
        value = self.attestation_policy().get("evidence_factor_unbacked", 0.5)
        try:
            return min(1.0, max(0.0, float(value)))
        except (TypeError, ValueError):
            return 0.5

    def refute_threshold(self) -> int:
        value = self.attestation_policy().get("refute_threshold", 2)
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return 2

    def require_execution_spec_on_register(self) -> bool:
        return bool(self.attestation_policy().get("require_execution_spec_on_register", False))

    def allowed_actions_for_class(self, adl_class: str) -> list[str]:
        actions = self._data.get("actions", {})
        result = []
        for name, raw in actions.items():
            allowed = raw.get("allowed_on", [])
            if adl_class in allowed:
                result.append(name)
        return sorted(result)

    def action_preconditions(self, name: str) -> list[dict[str, Any]]:
        actions = self._data.get("actions", {})
        entry = actions.get(name, {})
        return list(entry.get("preconditions", []))

    def action_side_effects(self, name: str) -> list[str]:
        actions = self._data.get("actions", {})
        entry = actions.get(name, {})
        return list(entry.get("side_effects", []))

    def list_mapping_types(self) -> list[str]:
        return list(self._data.get("mapping_types", []))

    def query_schema(
        self,
        predicate: str | None = None,
        from_status: str | None = None,
        to_status: str | None = None,
    ) -> dict[str, Any]:
        """Introspect the ontology registry as a JSON-serializable dict.

        Always includes ``path``, ``version``, ``classes``, ``predicates``,
        ``allowed_transitions``, ``scope_prefixes`` and ``mapping_types``.
        Optional filters narrow the response:

            predicate   — ``predicates`` becomes ``[predicate]`` when known
                          (``[]`` otherwise); adds ``predicate_valid`` and
                          ``allowed_mapping_types``
            from_status — restricts ``allowed_transitions`` to that source
            to_status   — with ``from_status``, adds ``is_valid_transition``
        """
        if predicate is not None:
            valid = self.validate_predicate(predicate)
            predicates = [predicate] if valid else []
            allowed_mapping_types = self.allowed_mapping_types(predicate) if valid else []
        else:
            predicates = self.list_predicates()
        if from_status is not None:
            transitions = {from_status: self.allowed_transitions(from_status)}
        else:
            transitions = self.status_transition_graph()
        data: dict[str, Any] = {
            "path": str(self._path),
            "version": self.version,
            "classes": self.list_classes(),
            "predicates": predicates,
            "allowed_transitions": transitions,
            "scope_prefixes": self.scope_prefixes(),
            "mapping_types": self.list_mapping_types(),
        }
        if predicate is not None:
            data["predicate_valid"] = valid
            data["allowed_mapping_types"] = allowed_mapping_types
        if from_status is not None and to_status is not None:
            data["is_valid_transition"] = self.is_valid_transition(from_status, to_status)
        return data

    def validate_taxonomy(
        self,
        metas: Mapping[str, OntoCleanClassMeta],
        subsumptions: Iterable[tuple[str, str]],
    ) -> list[str]:
        """Check a taxonomy's subsumption links against the OntoClean axioms.

        ``metas`` maps class names to their declared meta-properties;
        ``subsumptions`` are ``(subclass, superclass)`` pairs. Returns
        human-readable violation strings (empty = the taxonomy is valid).
        """
        return [
            violation.message
            for violation in OntoCleanEvaluator.evaluate_taxonomy(metas, subsumptions)
        ]


class RigidityMetaProperty(str, Enum):
    """OntoClean rigidity meta-property (Milestone 2a)."""

    RIGID = "rigid"
    NON_RIGID = "non_rigid"
    ANTI_RIGID = "anti_rigid"


class UnityCriterion(str, Enum):
    """OntoClean unity meta-property (Milestone 2a)."""

    UNIFIED = "unified"
    NON_UNIFIED = "non_unified"


class DependenceMetaProperty(str, Enum):
    """OntoClean dependence meta-property (Milestone 2a)."""

    RIGID_EXISTENTIAL = "rigid_existential"
    GENERIC = "generic"
    HISTORICAL = "historical"
    INDEPENDENT = "independent"


@dataclass(frozen=True)
class OntoCleanClassMeta:
    """Declared OntoClean meta-properties for one class in a taxonomy.

    ``None`` means the meta-property is unannotated: an unannotated
    value can never violate a subsumption axiom, so the evaluator
    simply skips it. ``carries_identity`` defaults to True because
    every ADL class carries the genesis-hash identity criterion by
    construction.
    """

    name: str
    rigidity: RigidityMetaProperty | None = None
    unity: UnityCriterion | None = None
    dependence: DependenceMetaProperty | None = None
    carries_identity: bool = True


@dataclass(frozen=True)
class OntoCleanViolation:
    """One violated OntoClean subsumption axiom between two classes."""

    axiom: str
    subclass: str
    superclass: str
    detail: str

    @property
    def message(self) -> str:
        """Human-readable form, as returned by ``validate_taxonomy``."""
        return f"OntoClean {self.axiom} violation: {self.detail}"


class OntoCleanEvaluator:
    """OntoClean subsumption-axiom evaluator (Milestone 2a).

    Implements the Guarino & Welty (2002) axioms over pairs of
    classes: a subsumption link ``subclass ⊆ superclass`` is valid
    only if the superclass's meta-properties are compatible with the
    subclass's:

    - rigidity: an anti-rigid superclass must not subsume a rigid
      subclass (~R cannot subsume +R).
    - unity: an anti-unity superclass must not subsume a unified
      subclass (~U cannot subsume +U). The tree's two-valued
      ``UnityCriterion`` has no "does not carry unity" middle value,
      so ``NON_UNIFIED`` is read as anti-unity (~U).
    - dependence: a dependent superclass must not subsume an
      independent subclass (+D cannot subsume -D). A superclass that
      declares any dependence other than ``INDEPENDENT`` counts as
      dependent; an unannotated subclass cannot be judged
      independent, so it never violates.
    - identity: a superclass that carries an identity criterion must
      not subsume a subclass that does not. Every ADL class carries
      the genesis-hash identity criterion by default, so this axiom
      is vacuous unless a class is explicitly annotated otherwise.

    The single-value ``evaluate_*`` helpers are vacuous by design: a
    subsumption axiom constrains a *pair* of classes, so one value
    alone can never violate it. Use :meth:`check_subsumption` or
    :meth:`evaluate_taxonomy` for real checks.
    """

    @staticmethod
    def evaluate_rigidity(value: object) -> bool:
        return True

    @staticmethod
    def evaluate_unity(value: object) -> bool:
        return True

    @staticmethod
    def evaluate_dependence(value: object) -> bool:
        return True

    @classmethod
    def check_subsumption(
        cls,
        subclass: OntoCleanClassMeta,
        superclass: OntoCleanClassMeta,
    ) -> list[OntoCleanViolation]:
        """Check one subsumption link ``subclass ⊆ superclass``.

        Returns every violated axiom (empty = the link is valid).
        """
        violations: list[OntoCleanViolation] = []
        if (
            superclass.rigidity is RigidityMetaProperty.ANTI_RIGID
            and subclass.rigidity is RigidityMetaProperty.RIGID
        ):
            violations.append(
                OntoCleanViolation(
                    axiom="rigidity",
                    subclass=subclass.name,
                    superclass=superclass.name,
                    detail=(
                        f"anti-rigid {superclass.name!r} must not subsume rigid {subclass.name!r}"
                    ),
                )
            )
        if (
            superclass.unity is UnityCriterion.NON_UNIFIED
            and subclass.unity is UnityCriterion.UNIFIED
        ):
            violations.append(
                OntoCleanViolation(
                    axiom="unity",
                    subclass=subclass.name,
                    superclass=superclass.name,
                    detail=(
                        f"anti-unity {superclass.name!r} must not subsume unified {subclass.name!r}"
                    ),
                )
            )
        if (
            superclass.dependence is not None
            and superclass.dependence is not DependenceMetaProperty.INDEPENDENT
            and subclass.dependence is DependenceMetaProperty.INDEPENDENT
        ):
            violations.append(
                OntoCleanViolation(
                    axiom="dependence",
                    subclass=subclass.name,
                    superclass=superclass.name,
                    detail=(
                        f"dependent {superclass.name!r} must not subsume "
                        f"independent {subclass.name!r}"
                    ),
                )
            )
        if superclass.carries_identity and not subclass.carries_identity:
            violations.append(
                OntoCleanViolation(
                    axiom="identity",
                    subclass=subclass.name,
                    superclass=superclass.name,
                    detail=(
                        f"{superclass.name!r} carries an identity criterion "
                        f"that {subclass.name!r} does not"
                    ),
                )
            )
        return violations

    @classmethod
    def evaluate_taxonomy(
        cls,
        metas: Mapping[str, OntoCleanClassMeta],
        subsumptions: Iterable[tuple[str, str]],
    ) -> list[OntoCleanViolation]:
        """Check every subsumption link in a taxonomy.

        ``metas`` maps class names to their declared meta-properties;
        ``subsumptions`` are ``(subclass, superclass)`` pairs. Links
        mentioning unknown classes are skipped (unannotated).
        """
        violations: list[OntoCleanViolation] = []
        for subclass_name, superclass_name in subsumptions:
            subclass = metas.get(subclass_name)
            superclass = metas.get(superclass_name)
            if subclass is None or superclass is None:
                continue
            violations.extend(cls.check_subsumption(subclass, superclass))
        return violations


@lru_cache(maxsize=1)
def default_ontology() -> OntologyManager:
    return OntologyManager()
