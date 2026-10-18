"""Source annotations for retrieval evaluation; grading belongs to the scorer.

The judge selects fixed source clauses/table cells instead of inventing quote
boundaries. Offsets always refer to the unchanged original passage. Separators
and empty table padding are not selectable evidence, but remain context cost.
"""

from dataclasses import dataclass
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_BOUNDARY = re.compile(r"\n|\||;|\.(?!\d)(?=\s|$)|(?<!\d),(?!\d)")


@dataclass(frozen=True)
class SourceSegment:
    id: int
    start: int
    end: int
    text: str


def source_segments(passage: str) -> list[SourceSegment]:
    """Split source clauses and table cells without changing source characters.

    Decimal points and thousands separators stay within numeric values. A
    source line break remains a boundary even when a sentence continues on the
    next line; the judge sees the whole passage alongside the indexed pieces.
    """
    segments = []
    start = 0
    for end in [match.start() for match in _BOUNDARY.finditer(passage)] + [len(passage)]:
        left = start
        while left < end and passage[left].isspace():
            left += 1
        right = end
        while right > left and passage[right - 1].isspace():
            right -= 1
        text = passage[left:right]
        if any(char.isalnum() for char in text):
            segments.append(SourceSegment(len(segments) + 1, left, right, text))
        start = end + 1
    return segments


class EvidenceContract(BaseModel):
    """Frozen required facts per unit and an explicit bank of eligible context."""

    model_config = ConfigDict(extra="forbid", strict=True)
    required_facts: dict[str, dict[str, str]] = Field(min_length=1)
    context_facts: dict[str, str]

    @model_validator(mode="after")
    def validate_facts(self) -> "EvidenceContract":
        ids = list(self.context_facts)
        for unit, facts in self.required_facts.items():
            if not unit or not facts:
                raise ValueError("Every source unit must declare required facts")
            ids.extend(facts)
        if len(ids) != len(set(ids)):
            raise ValueError("Fact IDs must be unique across required units and context")
        if any(not key or not claim.strip() for key, claim in self.fact_claims.items()):
            raise ValueError("Fact IDs and claims must be nonempty")
        return self

    @property
    def fact_claims(self) -> dict[str, str]:
        return {
            **{key: claim for facts in self.required_facts.values() for key, claim in facts.items()},
            **self.context_facts,
        }


@dataclass(frozen=True)
class RetrievalScore:
    unit_coverage: dict[str, Literal["absent", "partial", "complete"]]
    relevant_segment_ids: list[int]

    @property
    def grade(self) -> int:
        unit_grade = max({"absent": 0, "partial": 2, "complete": 3}[s] for s in self.unit_coverage.values())
        return unit_grade or int(bool(self.relevant_segment_ids))


class FactEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["absent", "supported", "contradicted"]
    segment_ids: list[int]

    @model_validator(mode="after")
    def validate_status(self) -> "FactEvidence":
        if (self.status == "absent") != (not self.segment_ids):
            raise ValueError("Absent facts have no evidence; supported or contradicted facts require evidence")
        return self


class RetrievalAnnotation(BaseModel):
    """Judge selects evidence for frozen facts; the scorer derives all coverage."""

    model_config = ConfigDict(extra="forbid", strict=True)
    fact_evidence: dict[str, FactEvidence] = Field(min_length=1)
    critique: str

    @classmethod
    def response_format(cls, contract: EvidenceContract) -> dict[str, Any]:
        """Constrain provider output to this case's exact frozen fact IDs."""
        schema = cls.model_json_schema()
        schema["properties"]["fact_evidence"] = {
            "type": "object",
            "properties": {key: {"$ref": "#/$defs/FactEvidence"} for key in contract.fact_claims},
            "required": list(contract.fact_claims),
            "additionalProperties": False,
        }
        return {
            "type": "json_schema",
            "json_schema": {"name": "kb_retrieval_annotation", "strict": True, "schema": schema},
        }

    def score(self, segments: list[SourceSegment], contract: EvidenceContract) -> RetrievalScore:
        if set(self.fact_evidence) != set(contract.fact_claims):
            raise ValueError("Annotations must contain exactly the declared source facts")
        supplied_ids = {segment.id for segment in segments}
        for evidence in self.fact_evidence.values():
            ids = evidence.segment_ids
            if len(ids) != len(set(ids)):
                raise ValueError("Evidence segment IDs must be unique within each fact")
            if not set(ids) <= supplied_ids:
                raise ValueError("Evidence segment IDs must identify the supplied passage")
        coverage = {}
        selected = set()
        for unit, facts in contract.required_facts.items():
            evidence = [self.fact_evidence[key] for key in facts]
            if any(fact.status == "contradicted" for fact in evidence):
                coverage[unit] = "absent"
                continue
            supported = sum(fact.status == "supported" for fact in evidence)
            coverage[unit] = "complete" if supported == len(facts) else "partial" if supported else "absent"
            selected.update(i for fact in evidence if fact.status == "supported" for i in fact.segment_ids)
        selected.update(
            i
            for key in contract.context_facts
            if self.fact_evidence[key].status == "supported"
            for i in self.fact_evidence[key].segment_ids
        )
        return RetrievalScore(coverage, sorted(selected))
