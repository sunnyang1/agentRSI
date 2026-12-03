"""Tests for OntoClean meta-property extensions (Milestone 2a)."""

from __future__ import annotations

from adl_lite.models import (
    ADLDocument,
    ADLFrontMatter,
    ADLRelationBlock,
    ADLType,
    DiscoveryStatus,
    ProvisionalNames,
)
from adl_lite.ontology import (
    DependenceMetaProperty,
    OntoCleanClassMeta,
    OntoCleanEvaluator,
    OntoCleanViolation,
    OntologyManager,
    RigidityMetaProperty,
    UnityCriterion,
)
from adl_lite.validator import ADLValidator


class TestUnityCriterion:
    def test_values(self) -> None:
        assert UnityCriterion.UNIFIED == "unified"
        assert UnityCriterion.NON_UNIFIED == "non_unified"


class TestDependenceMetaProperty:
    def test_values(self) -> None:
        assert DependenceMetaProperty.RIGID_EXISTENTIAL == "rigid_existential"
        assert DependenceMetaProperty.GENERIC == "generic"
        assert DependenceMetaProperty.HISTORICAL == "historical"
        assert DependenceMetaProperty.INDEPENDENT == "independent"


class TestRigidityMetaProperty:
    def test_values(self) -> None:
        assert RigidityMetaProperty.RIGID == "rigid"
        assert RigidityMetaProperty.NON_RIGID == "non_rigid"
        assert RigidityMetaProperty.ANTI_RIGID == "anti_rigid"


class TestOntoCleanEvaluator:
    def test_evaluate_rigidity(self) -> None:
        assert OntoCleanEvaluator.evaluate_rigidity(None) is True
        assert OntoCleanEvaluator.evaluate_rigidity("dummy") is True

    def test_evaluate_unity(self) -> None:
        assert OntoCleanEvaluator.evaluate_unity(None) is True
        assert OntoCleanEvaluator.evaluate_unity("dummy") is True

    def test_evaluate_dependence(self) -> None:
        assert OntoCleanEvaluator.evaluate_dependence(None) is True
        assert OntoCleanEvaluator.evaluate_dependence("dummy") is True


# ---------------------------------------------------------------------------
# Real subsumption-axiom checks (Guarino & Welty 2002)
# ---------------------------------------------------------------------------


def _meta(
    name: str,
    rigidity: RigidityMetaProperty | None = None,
    unity: UnityCriterion | None = None,
    dependence: DependenceMetaProperty | None = None,
    carries_identity: bool = True,
) -> OntoCleanClassMeta:
    return OntoCleanClassMeta(
        name=name,
        rigidity=rigidity,
        unity=unity,
        dependence=dependence,
        carries_identity=carries_identity,
    )


class TestOntoCleanClassMeta:
    def test_defaults(self) -> None:
        meta = OntoCleanClassMeta(name="concept")
        assert meta.rigidity is None
        assert meta.unity is None
        assert meta.dependence is None
        assert meta.carries_identity is True

    def test_frozen(self) -> None:
        meta = OntoCleanClassMeta(name="concept")
        try:
            meta.name = "other"  # type: ignore[misc]
        except Exception as exc:  # noqa: BLE001
            assert isinstance(exc, AttributeError)
        else:  # pragma: no cover - frozen dataclass must raise
            raise AssertionError("OntoCleanClassMeta must be frozen")


class TestCheckSubsumption:
    def test_rigidity_violation(self) -> None:
        violations = OntoCleanEvaluator.check_subsumption(
            _meta("person", rigidity=RigidityMetaProperty.RIGID),
            _meta("student", rigidity=RigidityMetaProperty.ANTI_RIGID),
        )
        assert [v.axiom for v in violations] == ["rigidity"]
        assert violations[0].subclass == "person"
        assert violations[0].superclass == "student"
        assert "anti-rigid" in violations[0].detail

    def test_rigidity_valid_pairs(self) -> None:
        # Anti-rigid subclass under a rigid superclass is fine.
        assert not OntoCleanEvaluator.check_subsumption(
            _meta("student", rigidity=RigidityMetaProperty.ANTI_RIGID),
            _meta("person", rigidity=RigidityMetaProperty.RIGID),
        )
        # Rigid under rigid, and non-rigid under anti-rigid, are fine.
        assert not OntoCleanEvaluator.check_subsumption(
            _meta("person", rigidity=RigidityMetaProperty.RIGID),
            _meta("entity", rigidity=RigidityMetaProperty.RIGID),
        )
        assert not OntoCleanEvaluator.check_subsumption(
            _meta("entity", rigidity=RigidityMetaProperty.NON_RIGID),
            _meta("student", rigidity=RigidityMetaProperty.ANTI_RIGID),
        )

    def test_unity_violation(self) -> None:
        violations = OntoCleanEvaluator.check_subsumption(
            _meta("amount-of-water", unity=UnityCriterion.UNIFIED),
            _meta("water", unity=UnityCriterion.NON_UNIFIED),
        )
        assert [v.axiom for v in violations] == ["unity"]
        assert "anti-unity" in violations[0].detail

    def test_unity_valid_pairs(self) -> None:
        # Unified subclass under a unified superclass is fine.
        assert not OntoCleanEvaluator.check_subsumption(
            _meta("amount-of-water", unity=UnityCriterion.UNIFIED),
            _meta("portion", unity=UnityCriterion.UNIFIED),
        )
        # Anti-unity subclass under an anti-unity superclass is fine.
        assert not OntoCleanEvaluator.check_subsumption(
            _meta("water", unity=UnityCriterion.NON_UNIFIED),
            _meta("stuff", unity=UnityCriterion.NON_UNIFIED),
        )

    def test_dependence_violation(self) -> None:
        violations = OntoCleanEvaluator.check_subsumption(
            _meta("hole", dependence=DependenceMetaProperty.INDEPENDENT),
            _meta("cave", dependence=DependenceMetaProperty.RIGID_EXISTENTIAL),
        )
        assert [v.axiom for v in violations] == ["dependence"]
        assert "dependent" in violations[0].detail

    def test_dependence_valid_pairs(self) -> None:
        # Dependent subclass under a dependent superclass is fine.
        assert not OntoCleanEvaluator.check_subsumption(
            _meta("hole", dependence=DependenceMetaProperty.GENERIC),
            _meta("cave", dependence=DependenceMetaProperty.RIGID_EXISTENTIAL),
        )
        # Unannotated subclass cannot be judged independent: no violation.
        assert not OntoCleanEvaluator.check_subsumption(
            _meta("hole"),
            _meta("cave", dependence=DependenceMetaProperty.RIGID_EXISTENTIAL),
        )
        # Independent under independent is fine.
        assert not OntoCleanEvaluator.check_subsumption(
            _meta("hole", dependence=DependenceMetaProperty.INDEPENDENT),
            _meta("void", dependence=DependenceMetaProperty.INDEPENDENT),
        )

    def test_identity_violation(self) -> None:
        violations = OntoCleanEvaluator.check_subsumption(
            _meta("nameless", carries_identity=False),
            _meta("person", carries_identity=True),
        )
        assert [v.axiom for v in violations] == ["identity"]

    def test_identity_valid_by_default(self) -> None:
        # Every ADL class carries the genesis-hash identity criterion.
        assert not OntoCleanEvaluator.check_subsumption(_meta("person"), _meta("entity"))

    def test_unannotated_pair_is_valid(self) -> None:
        assert not OntoCleanEvaluator.check_subsumption(_meta("a"), _meta("b"))

    def test_multiple_violations(self) -> None:
        violations = OntoCleanEvaluator.check_subsumption(
            _meta(
                "person",
                rigidity=RigidityMetaProperty.RIGID,
                unity=UnityCriterion.UNIFIED,
                dependence=DependenceMetaProperty.INDEPENDENT,
                carries_identity=False,
            ),
            _meta(
                "student",
                rigidity=RigidityMetaProperty.ANTI_RIGID,
                unity=UnityCriterion.NON_UNIFIED,
                dependence=DependenceMetaProperty.GENERIC,
                carries_identity=True,
            ),
        )
        assert [v.axiom for v in violations] == [
            "rigidity",
            "unity",
            "dependence",
            "identity",
        ]


class TestEvaluateTaxonomy:
    def test_valid_taxonomy(self) -> None:
        metas = {
            "person": _meta("person", rigidity=RigidityMetaProperty.RIGID),
            "student": _meta("student", rigidity=RigidityMetaProperty.ANTI_RIGID),
        }
        assert not OntoCleanEvaluator.evaluate_taxonomy(metas, [("student", "person")])

    def test_violating_taxonomy(self) -> None:
        metas = {
            "person": _meta("person", rigidity=RigidityMetaProperty.RIGID),
            "student": _meta("student", rigidity=RigidityMetaProperty.ANTI_RIGID),
        }
        violations = OntoCleanEvaluator.evaluate_taxonomy(metas, [("person", "student")])
        assert [v.axiom for v in violations] == ["rigidity"]

    def test_unknown_classes_skipped(self) -> None:
        metas = {"person": _meta("person", rigidity=RigidityMetaProperty.RIGID)}
        assert not OntoCleanEvaluator.evaluate_taxonomy(
            metas, [("person", "unknown"), ("unknown", "person")]
        )


class TestOntologyManagerValidateTaxonomy:
    def test_valid_returns_no_messages(self) -> None:
        metas = {
            "person": _meta("person", rigidity=RigidityMetaProperty.RIGID),
            "student": _meta("student", rigidity=RigidityMetaProperty.ANTI_RIGID),
        }
        assert OntologyManager().validate_taxonomy(metas, [("student", "person")]) == []

    def test_violation_returns_message(self) -> None:
        metas = {
            "person": _meta("person", rigidity=RigidityMetaProperty.RIGID),
            "student": _meta("student", rigidity=RigidityMetaProperty.ANTI_RIGID),
        }
        messages = OntologyManager().validate_taxonomy(metas, [("person", "student")])
        assert len(messages) == 1
        assert "rigidity" in messages[0]
        assert "person" in messages[0] and "student" in messages[0]


def _doc_with_subsumption(subclass: str, superclass: str) -> ADLDocument:
    return ADLDocument(
        front_matter=ADLFrontMatter(
            adl_type=ADLType.CONCEPT,
            adl_id=subclass,
            status=DiscoveryStatus.VALIDATED,
            confidence=0.8,
            scope="public",
            provisional_names=ProvisionalNames(en=subclass),
        ),
        markdown_body="A test concept.",
        adl_blocks=[
            ADLRelationBlock(source=subclass, relation="specialisation-of", target=superclass)
        ],
    )


class TestADLValidatorTaxonomy:
    def test_valid_doc_has_no_ontoclean_errors(self) -> None:
        metas = {
            "person": _meta("person", rigidity=RigidityMetaProperty.RIGID),
            "student": _meta("student", rigidity=RigidityMetaProperty.ANTI_RIGID),
        }
        doc = _doc_with_subsumption("student", "person")
        errors = ADLValidator(taxonomy_metas=metas).validate_document(doc)
        assert not any("OntoClean" in e for e in errors)

    def test_violating_doc_reports_axiom(self) -> None:
        metas = {
            "person": _meta("person", rigidity=RigidityMetaProperty.RIGID),
            "student": _meta("student", rigidity=RigidityMetaProperty.ANTI_RIGID),
        }
        doc = _doc_with_subsumption("person", "student")
        errors = ADLValidator(taxonomy_metas=metas).validate_document(doc)
        assert any("OntoClean rigidity violation" in e for e in errors)

    def test_no_taxonomy_metas_skips_check(self) -> None:
        doc = _doc_with_subsumption("person", "student")
        errors = ADLValidator().validate_document(doc)
        assert not any("OntoClean" in e for e in errors)


class TestOntoCleanViolation:
    def test_message(self) -> None:
        violation = OntoCleanViolation(
            axiom="rigidity",
            subclass="person",
            superclass="student",
            detail="anti-rigid 'student' must not subsume rigid 'person'",
        )
        assert violation.message == (
            "OntoClean rigidity violation: anti-rigid 'student' must not subsume rigid 'person'"
        )
