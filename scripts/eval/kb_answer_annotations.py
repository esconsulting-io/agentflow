"""Judge answer semantics and verify citations against actual provider evidence."""

from dataclasses import dataclass
import json
import re
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from framework.knowledge.citation_locator import parse_kb_document_locator

ANSWER_WEIGHTS = {"correctness": 30, "completeness": 25, "groundedness": 20, "citations": 10, "routing": 15}
_CITATION = re.compile(r"<cite\b[^>]*(?:/>|>.*?</cite\s*>)", re.DOTALL)


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    critique: StrictStr
    correctness: float = Field(ge=0, le=1)
    completeness: float = Field(ge=0, le=1)
    groundedness: float = Field(ge=0, le=1)
    citations: float = Field(ge=0, le=1)
    routing: float = Field(ge=0, le=1)
    material_unsupported_claims: list[StrictStr]
    fabricated_citations: list[StrictStr]
    missing_requirements: list[StrictStr]
    passed: StrictBool


@dataclass(frozen=True)
class CitationAudit:
    citation_count: int
    invalid: list[str]
    identity_passed: bool


def audit_citation_identity(
    answer: str,
    delivered_projections: list[dict],
    *,
    citations_required: bool,
    delivered_document_reads: list[str] | None = None,
) -> CitationAudit:
    """Resolve exact citation identities in the evidence the model received.

    This proves identity, not semantic entailment. Repeated delivery of the same
    identity is allowed only with identical content. Original full retrieval
    responses must not replace the smaller provider projections here.
    """
    identities = {}
    for projection in delivered_projections:
        for group in projection["results"]:
            source = group["source"]
            document = projection["documents"][source]
            for chunk in group["chunks"]:
                identity = (chunk["citation_id"], source, document["file_name"], str(chunk["chunk_index"]))
                if identity in identities and identities[identity] != chunk["content"]:
                    raise ValueError("A delivered citation identity has conflicting content")
                identities[identity] = chunk["content"]
    document_identities = {}
    for read in delivered_document_reads or []:
        header, separator, content = read.partition("**Content:**\n")
        if not separator:
            raise ValueError("A document read has no content boundary")
        contracts = re.findall(r"^\*\*Citation:\*\* (.+)$", header, re.MULTILINE)
        if not contracts:
            continue
        if len(contracts) != 1:
            raise ValueError("A document read has multiple citation contracts")
        contract = json.loads(contracts[0])
        keys = {"type", "url", "file", "kb_name", "start_line", "end_line"}
        if not isinstance(contract, dict) or set(contract) != keys or contract["type"] != "kb_document":
            raise ValueError("A document read has an invalid citation contract")
        if any(not isinstance(value, str) or not value for value in contract.values()):
            raise ValueError("Document citation attributes must be nonempty strings")
        parse_kb_document_locator(contract["url"])
        bounds = re.search(r"^\*\*Lines:\*\* ([1-9][0-9]*)-([1-9][0-9]*) of ([1-9][0-9]*)$", header, re.MULTILINE)
        if (
            not bounds
            or (contract["start_line"], contract["end_line"]) != bounds.group(1, 2)
            or not int(bounds[1]) <= int(bounds[2]) <= int(bounds[3])
        ):
            raise ValueError("A document citation does not match the actual read line range")
        line_count = int(bounds[2]) - int(bounds[1]) + 1
        delivered_lines = content.splitlines()
        if len(delivered_lines) < line_count:
            raise ValueError("A document citation line range exceeds the delivered content")
        identity = tuple(sorted(contract.items()))
        passage = "\n".join(delivered_lines[:line_count])
        if identity in document_identities and document_identities[identity] != passage:
            raise ValueError("A delivered document citation identity has conflicting content")
        document_identities[identity] = passage
    tags = list(_CITATION.finditer(answer))
    invalid = []
    if len(re.findall(r"<cite\b", answer)) != len(tags):
        invalid.append("Unclosed or malformed citation markup")
    for tag in tags:
        try:
            attrs = ElementTree.fromstring(tag.group()).attrib
        except ElementTree.ParseError:
            invalid.append("Citation is not well-formed XML")
            continue
        identity = tuple(attrs.get(key) for key in ("id", "url", "file", "chunk_index"))
        if attrs.get("type") == "kb_document":
            valid = tuple(sorted(attrs.items())) in document_identities
        else:
            valid = (
                set(attrs) == {"type", "id", "url", "file", "chunk_index"}
                and attrs["type"] == "kb"
                and identity in identities
            )
        if not valid:
            invalid.append("Citation identity was absent from actual provider evidence")
    return CitationAudit(len(tags), invalid, not invalid and (bool(tags) or not citations_required))


def answer_semantic_score(verdict: Verdict, *, citations_applicable: bool = True) -> float:
    """Normalize applicable answer weights; routing is evaluated separately."""
    weights = {
        key: weight
        for key, weight in ANSWER_WEIGHTS.items()
        if key != "routing" and (key != "citations" or citations_applicable)
    }
    return 100 * sum(getattr(verdict, key) * weight for key, weight in weights.items()) / sum(weights.values())


def answer_semantic_passed(
    verdict: Verdict, citation_audit: CitationAudit, *, citations_applicable: bool = True
) -> bool:
    return bool(
        not verdict.missing_requirements
        and not verdict.material_unsupported_claims
        and not verdict.fabricated_citations
        and citation_audit.identity_passed
        and answer_semantic_score(verdict, citations_applicable=citations_applicable) >= 90
        and verdict.correctness >= 0.9
        and verdict.completeness >= 0.9
        and verdict.groundedness == 1
        and (not citations_applicable or verdict.citations >= 0.9)
    )
