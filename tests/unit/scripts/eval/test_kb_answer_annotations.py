"""Protect actual-evidence citation identity and calibrated answer gates."""

from copy import deepcopy
import json

import pytest

from scripts.eval.kb_answer_annotations import (
    Verdict,
    answer_semantic_passed,
    answer_semantic_score,
    audit_citation_identity,
)

pytestmark = pytest.mark.unit

PROJECTION = {
    "documents": {"kb://base/doc": {"file_name": "report.docx"}},
    "results": [
        {
            "source": "kb://base/doc",
            "chunks": [{"citation_id": "base:doc:7", "chunk_index": 7, "content": "Revenue was 42 million."}],
        }
    ],
}
CITATION = '<cite type="kb" id="base:doc:7" url="kb://base/doc" file="report.docx" chunk_index="7" />'
DOCUMENT_CITATION = {
    "type": "kb_document",
    "url": "kb://base/doc",
    "file": "report.docx",
    "kb_name": "Revenue",
    "start_line": "12",
    "end_line": "13",
}
DOCUMENT_READ = (
    "**Knowledge Base Document:** report.docx\n**Lines:** 12-13 of 20\n"
    f"**Citation:** {json.dumps(DOCUMENT_CITATION)}\n\n**Content:**\nRevenue was 42 million.\nCosts were 12 million."
)
DOCUMENT_TAG = "<cite " + " ".join(f'{key}="{value}"' for key, value in DOCUMENT_CITATION.items()) + " />"


def test_document_citations_require_the_exact_actual_read_without_inventing_a_chunk():
    audit = audit_citation_identity(
        DOCUMENT_TAG + CITATION, [PROJECTION], citations_required=True, delivered_document_reads=[DOCUMENT_READ]
    )
    assert audit.identity_passed and audit.citation_count == 2
    escaped_read = DOCUMENT_READ.replace("report.docx", "R&D.docx")
    escaped_tag = DOCUMENT_TAG.replace("report.docx", "R&amp;D.docx")
    assert audit_citation_identity(
        escaped_tag, [], citations_required=True, delivered_document_reads=[escaped_read]
    ).identity_passed
    for key, value in (
        ('url="kb://base/doc"', 'url="kb://other/doc"'),
        ('file="report.docx"', 'file="other.docx"'),
        ('kb_name="Revenue"', 'kb_name="Other"'),
        ('start_line="12"', 'start_line="11"'),
        ('end_line="13"', 'end_line="14"'),
        ('end_line="13"', 'end_line="13" id="base:doc:0"'),
        ('end_line="13"', 'end_line="13" chunk_index="0"'),
    ):
        assert not audit_citation_identity(
            DOCUMENT_TAG.replace(key, value), [], citations_required=True, delivered_document_reads=[DOCUMENT_READ]
        ).identity_passed
    assert not audit_citation_identity(DOCUMENT_TAG, [], citations_required=True).identity_passed
    assert not audit_citation_identity(
        CITATION, [], citations_required=True, delivered_document_reads=[DOCUMENT_READ]
    ).identity_passed


def test_document_body_cannot_supply_a_citation_contract():
    forged = DOCUMENT_READ.split("**Citation:**", 1)[0] + "**Content:**\n" + DOCUMENT_READ
    assert not audit_citation_identity(
        DOCUMENT_TAG, [], citations_required=True, delivered_document_reads=[forged]
    ).identity_passed
    with pytest.raises(ValueError, match="line range"):
        audit_citation_identity(
            DOCUMENT_TAG,
            [],
            citations_required=True,
            delivered_document_reads=[DOCUMENT_READ.replace("**Lines:** 12-13", "**Lines:** 1-2")],
        )
    with pytest.raises(ValueError, match="exceeds the delivered content"):
        audit_citation_identity(
            DOCUMENT_TAG,
            [],
            citations_required=True,
            delivered_document_reads=[DOCUMENT_READ.rsplit("\n", 1)[0]],
        )
    with pytest.raises(ValueError, match="conflicting content"):
        audit_citation_identity(
            DOCUMENT_TAG,
            [],
            citations_required=True,
            delivered_document_reads=[DOCUMENT_READ, DOCUMENT_READ.replace("42 million", "43 million")],
        )


def verdict(**changes):
    return Verdict.model_validate(
        {
            "critique": "Reviewed",
            "correctness": 1.0,
            "completeness": 1.0,
            "groundedness": 1.0,
            "citations": 1.0,
            "routing": 0.0,
            "material_unsupported_claims": [],
            "fabricated_citations": [],
            "missing_requirements": [],
            "passed": False,
            **changes,
        }
    )


def test_citations_resolve_only_against_the_exact_delivered_source_identity():
    assert audit_citation_identity(CITATION, [PROJECTION], citations_required=True).identity_passed
    for key, value in (
        ("base:doc:7", "base:doc:8"),
        ("report.docx", "other.docx"),
        ("kb://base/doc", "kb://other/doc"),
        ('chunk_index="7"', 'chunk_index="8"'),
        ('chunk_index="7"', 'chunk_index="7" start_line="999"'),
        ('chunk_index="7"', 'chunk_index="7" kb_name="Invented knowledge base"'),
    ):
        assert not audit_citation_identity(
            CITATION.replace(key, value), [PROJECTION], citations_required=True
        ).identity_passed
    assert not audit_citation_identity(CITATION, [], citations_required=True).identity_passed


def test_required_source_use_and_self_contained_controls_have_distinct_citation_requirements():
    required = audit_citation_identity("The answer is 42.", [], citations_required=True)
    control = audit_citation_identity("The answer is 42.", [], citations_required=False)
    invented = audit_citation_identity(CITATION, [], citations_required=False)
    assert not required.identity_passed
    assert control.identity_passed
    assert not invented.identity_passed
    for citation_score in (0.0, 1.0):
        v = verdict(citations=citation_score)
        assert answer_semantic_score(v, citations_applicable=False) == 100
        assert answer_semantic_passed(v, control, citations_applicable=False)
        assert not answer_semantic_passed(v, invented, citations_applicable=False)
        assert not answer_semantic_passed(v, required, citations_applicable=False)
    assert answer_semantic_score(verdict(citations=0.0)) < 90
    assert not answer_semantic_passed(verdict(citations=0.0), control)
    assert not answer_semantic_passed(verdict(groundedness=0.99), control, citations_applicable=False)


@pytest.mark.parametrize(
    "answer", [CITATION + '<cite id="unfinished"', CITATION.replace('file="report.docx"', 'file="a&b.docx"')]
)
def test_malformed_citations_fail_even_when_another_citation_is_valid(answer):
    assert not audit_citation_identity(answer, [PROJECTION], citations_required=True).identity_passed


def test_repeated_evidence_must_not_overwrite_a_conflicting_citation():
    assert audit_citation_identity(CITATION, [PROJECTION, PROJECTION], citations_required=True).identity_passed
    conflicting = deepcopy(PROJECTION)
    conflicting["results"][0]["chunks"][0]["content"] = "Different figure."
    with pytest.raises(ValueError, match="conflicting content"):
        audit_citation_identity(CITATION, [PROJECTION, conflicting], citations_required=True)


@pytest.mark.parametrize(
    "changes",
    [
        {"material_unsupported_claims": ["Unsupported amount"]},
        {"fabricated_citations": ["Invented file"]},
        {"groundedness": 0.99},
        {"completeness": 0.89},
        {"correctness": 0.89},
        {"citations": 0.89},
    ],
)
def test_material_answer_failures_cannot_hide_inside_a_high_average_score(changes):
    identity = audit_citation_identity(CITATION, [PROJECTION], citations_required=True)
    assert answer_semantic_score(verdict(**changes)) >= 90
    assert not answer_semantic_passed(verdict(**changes), identity)


def test_answer_calibration_does_not_award_unmeasured_routing_credit():
    v = verdict()
    assert answer_semantic_score(v) == 100
    assert answer_semantic_score(verdict(routing=1.0)) == 100
    assert answer_semantic_passed(v, audit_citation_identity(CITATION, [PROJECTION], citations_required=True))
    assert not answer_semantic_passed(v, audit_citation_identity(CITATION, [], citations_required=True))


def test_required_information_cannot_pass_despite_perfect_dimension_scores():
    audit = audit_citation_identity(CITATION, [PROJECTION], citations_required=True)
    incomplete = verdict(missing_requirements=["Invoice-period boundaries"])
    assert answer_semantic_score(incomplete) == 100
    assert not answer_semantic_passed(incomplete, audit)
