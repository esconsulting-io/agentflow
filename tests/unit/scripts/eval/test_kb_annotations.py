"""Protect retrieval scores from fabricated evidence and formatting inflation."""

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as SchemaValidationError
from pydantic import ValidationError
import pytest

from scripts.eval.kb_annotations import EvidenceContract, FactEvidence, RetrievalAnnotation, source_segments

pytestmark = pytest.mark.unit


def annotation_for(facts):
    return RetrievalAnnotation(
        fact_evidence={
            key: FactEvidence(status="supported" if ids else "absent", segment_ids=ids) for key, ids in facts.items()
        },
        critique="Source review",
    )


def test_financial_cells_preserve_figures_without_selectable_empty_columns():
    passage = "(In millions) | \u00a0 | 2025 | 2024 | 2023\nNet cash from operations | 136,162 | 118,548 | 87,582"
    segments = source_segments(passage)
    assert [s.text for s in segments] == [
        "(In millions)",
        "2025",
        "2024",
        "2023",
        "Net cash from operations",
        "136,162",
        "118,548",
        "87,582",
    ]
    assert all(passage[s.start : s.end] == s.text for s in segments)
    contract = EvidenceContract(
        required_facts={
            "cash": {
                "units": "Amounts are in millions",
                "years": "Years include 2025 and 2024",
                "values": "Cash values",
            }
        },
        context_facts={},
    )
    annotation = annotation_for({"units": [1], "years": [2, 3], "values": []})
    score = annotation.score(segments, contract)
    assert score.unit_coverage == {"cash": "partial"}
    assert score.grade == 2
    annotation.fact_evidence["values"] = FactEvidence(status="supported", segment_ids=[5, 6, 7])
    score = annotation.score(segments, contract)
    assert score.unit_coverage == {"cash": "complete"}
    assert score.grade == 3
    selected = {s.text for s in segments if s.id in score.relevant_segment_ids}
    assert selected == {"(In millions)", "2025", "2024", "Net cash from operations", "136,162", "118,548"}


def test_cross_line_qualifier_is_separate_evidence_and_decimal_remains_intact():
    passage = (
        "License rate $20.50; 505 April licenses. Annual invoice $10,000.\n"
        "Current outcomes characterize how or to what extent\nbeing achieved."
    )
    assert [s.text for s in source_segments(passage)] == [
        "License rate $20.50",
        "505 April licenses",
        "Annual invoice $10,000",
        "Current outcomes characterize how or to what extent",
        "being achieved",
    ]


@pytest.mark.parametrize(
    "facts,coverage,grade",
    [
        ({"definition": [1], "qualifier": [2], "background": []}, "complete", 3),
        ({"definition": [1], "qualifier": [], "background": [3]}, "partial", 2),
        ({"definition": [], "qualifier": [], "background": [3]}, "absent", 1),
        ({"definition": [], "qualifier": [], "background": []}, "absent", 0),
    ],
)
def test_required_qualifiers_and_context_have_distinct_score_effects(facts, coverage, grade):
    contract = EvidenceContract(
        required_facts={"unit": {"definition": "Definition", "qualifier": "Required qualification"}},
        context_facts={"background": "Eligible interpretive context"},
    )
    annotation = annotation_for(facts)
    score = annotation.score(source_segments("Definition. Required qualification. Interpretive context."), contract)
    assert score.unit_coverage == {"unit": coverage}
    assert score.grade == grade
    assert score.relevant_segment_ids == sorted({i for ids in facts.values() for i in ids})


def test_model_cannot_override_grade_or_coerce_segment_identity():
    for values in [
        {"grade": 3, "fact_evidence": {"fact": {"status": "supported", "segment_ids": [1]}}},
        {"unit_coverage": {"unit": "complete"}, "fact_evidence": {"fact": {"status": "supported", "segment_ids": [1]}}},
        {"fact_evidence": {"fact": {"status": "supported", "segment_ids": [True]}}},
        {"fact_evidence": {"fact": {"status": "supported", "segment_ids": ["1"]}}},
    ]:
        with pytest.raises(ValidationError):
            RetrievalAnnotation.model_validate({"critique": "Source", **values})


@pytest.mark.parametrize(
    "facts,error",
    [
        ({"unknown": [1]}, "Annotations must contain exactly the declared source facts"),
        ({"fact": [1], "invented": [1]}, "Annotations must contain exactly the declared source facts"),
        ({"fact": [999]}, "Evidence segment IDs must identify the supplied passage"),
        ({"fact": [1, 1]}, "Evidence segment IDs must be unique within each fact"),
    ],
)
def test_invalid_evidence_cannot_enter_a_scored_result(facts, error):
    contract = EvidenceContract(required_facts={"unit": {"fact": "Actual source"}}, context_facts={})
    annotation = annotation_for(facts)
    with pytest.raises(ValueError, match=f"^{error}$"):
        annotation.score(source_segments("Actual source."), contract)


def test_fact_credit_is_deduplicated_when_one_clause_supports_multiple_units():
    contract = EvidenceContract(
        required_facts={"definition": {"definition-fact": "Definition"}, "context": {"context-fact": "Context"}},
        context_facts={},
    )
    annotation = annotation_for({"definition-fact": [1], "context-fact": [1]})
    score = annotation.score(source_segments("Definition with context."), contract)
    assert score.unit_coverage == {"definition": "complete", "context": "complete"}
    assert score.relevant_segment_ids == [1]


def test_wrong_figures_receive_no_credit_from_correct_year_or_unit_labels():
    contract = EvidenceContract(
        required_facts={"revenue": {"period": "FY2025", "value": "Product revenue is 63,946 million"}},
        context_facts={},
    )
    annotation = RetrievalAnnotation(
        fact_evidence={
            "period": FactEvidence(status="supported", segment_ids=[1]),
            "value": FactEvidence(status="contradicted", segment_ids=[1]),
        },
        critique="The year is correct, but the reported amount is wrong.",
    )
    score = annotation.score(source_segments("FY2025 product revenue was 217,778 million."), contract)
    assert score.unit_coverage == {"revenue": "absent"}
    assert score.grade == 0
    assert score.relevant_segment_ids == []


@pytest.mark.parametrize("status,ids", [("supported", []), ("contradicted", []), ("absent", [1])])
def test_fact_status_requires_matching_source_evidence(status, ids):
    with pytest.raises(ValidationError, match="Absent facts have no evidence"):
        FactEvidence(status=status, segment_ids=ids)


@pytest.mark.parametrize(
    "required,context,error",
    [
        ({"unit": {}}, {}, "Every source unit must declare required facts"),
        ({"unit": {"fact": "Required"}}, {"fact": "Context"}, "Fact IDs must be unique"),
        ({"unit": {"fact": " "}}, {}, "Fact IDs and claims must be nonempty"),
    ],
)
def test_ambiguous_gold_contracts_are_rejected(required, context, error):
    with pytest.raises(ValidationError, match=error):
        EvidenceContract(required_facts=required, context_facts=context)


def test_provider_schema_rejects_extra_unit_ids_and_missing_required_fact_ids():
    contract = EvidenceContract(
        required_facts={"monthly-price-usage": {"monthly:rate": "Rate", "monthly:usage": "Usage"}},
        context_facts={},
    )
    schema = RetrievalAnnotation.response_format(contract)["json_schema"]["schema"]
    validator = Draft202012Validator(schema)
    valid = annotation_for({"monthly:rate": [1], "monthly:usage": [2]}).model_dump()
    validator.validate(valid)
    extra = {
        **valid,
        "fact_evidence": {**valid["fact_evidence"], "monthly-price-usage": valid["fact_evidence"]["monthly:rate"]},
    }
    with pytest.raises(SchemaValidationError, match="Additional properties are not allowed"):
        validator.validate(extra)
    missing = {**valid, "fact_evidence": {"monthly:rate": valid["fact_evidence"]["monthly:rate"]}}
    with pytest.raises(SchemaValidationError, match="is a required property"):
        validator.validate(missing)
