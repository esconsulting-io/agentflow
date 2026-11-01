"""Describe observed metadata without coercing values or guessing from field names."""

from datetime import date, datetime
import math
from typing import Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, field_validator

from framework.knowledge.metadata_filters import is_metadata_filter_field

MetadataScalar = str | StrictBool | StrictInt | StrictFloat


class MetadataSchemaField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str
    label: str
    type: Literal["text", "number", "date", "boolean", "select", "unsupported"]
    description: str
    coverage: float
    possibleValues: list[str] | None = None
    sampleValues: list[MetadataScalar] = Field(default_factory=list)
    min: StrictInt | StrictFloat | None = None
    max: StrictInt | StrictFloat | None = None
    unsupported_reason: str | None = None


class MetadataSchemaAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp: datetime
    kb_id: UUID
    kb_name: str
    sample_size: int


class MetadataSchemaResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: list[MetadataSchemaField]
    total_documents_analyzed: int
    enrichment_enabled: bool
    analysis_metadata: MetadataSchemaAnalysis


class MultiKnowledgeBaseMetadataRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kb_ids: list[UUID] = Field(min_length=1, max_length=25)
    sample_size: int = Field(100, strict=True, ge=10, le=100, description="Maximum sampled chunks per knowledge base")

    @field_validator("kb_ids")
    @classmethod
    def unique_ids(cls, value: list[UUID]) -> list[UUID]:
        if len(set(value)) != len(value):
            raise ValueError("Knowledge base IDs must be unique")
        return value


class KnowledgeBaseMetadataSample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kb_id: UUID
    sample_count: int


class MultiKnowledgeBaseMetadataResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: list[MetadataSchemaField]
    total_documents_analyzed: int
    samples: list[KnowledgeBaseMetadataSample]
    sample_size: int
    timestamp: datetime


_INTERNAL_FIELDS = {
    "id",
    "content",
    "embeddings",
    "vector",
    "chunk_quality",
    "original_content",
    "context",
    "kb_cache_fingerprint",
    "kb_source_text",
    "kb_chunk_index",
    "document_uuid",
    "document_id",
    "next_chunk_id",
    "prev_chunk_id",
    "s3_key",
}


def _calendar_date(value: str) -> bool:
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def describe_metadata(metadata_rows: list[dict[str, object]]) -> list[MetadataSchemaField]:
    """Infer a stable type from the entire bounded sample, keeping scalar JSON types."""
    observed: dict[str, list[object]] = {}
    for metadata in metadata_rows:
        for key, value in metadata.items():
            if key not in _INTERNAL_FIELDS:
                observed.setdefault(key, []).append(value)

    fields = []
    for key, values in observed.items():
        present = [value for value in values if value is not None and value != ""]
        kinds = {
            "boolean"
            if isinstance(value, bool)
            else "number"
            if isinstance(value, (int, float)) and math.isfinite(value)
            else "string"
            if isinstance(value, str)
            else "complex"
            for value in present
        }
        field = MetadataSchemaField(
            value=key,
            label=key.replace("_", " ").title(),
            type="unsupported",
            description=f"Present in {len(values)}/{len(metadata_rows)} sampled chunks",
            coverage=round(len(values) / len(metadata_rows) * 100, 1),
        )
        if not is_metadata_filter_field(key):
            field.unsupported_reason = "This field name is not supported by metadata filters."
        elif not present:
            field.unsupported_reason = "Only empty values were observed in the sample."
        elif len(kinds) != 1:
            field.unsupported_reason = "The sample contains different metadata value types."
        elif kinds == {"complex"}:
            field.unsupported_reason = "Array or object values require structured metadata filtering."
        elif kinds == {"boolean"}:
            field.type = "boolean"
            field.sampleValues = sorted(set(cast(list[bool], present)))
        elif kinds == {"number"}:
            field.type = "number"
            numbers = cast(list[int | float], present)
            field.min, field.max = min(numbers), max(numbers)
            field.sampleValues = [field.min, field.max] if field.min != field.max else [field.min]
        else:
            strings = sorted(set(cast(list[str], present)))
            if all(_calendar_date(value) for value in strings):
                field.type = "date"
                field.sampleValues = [strings[0], strings[-1]] if len(strings) > 1 else [strings[0]]
            elif key in {"created_date", "modified_date", "date"}:
                field.unsupported_reason = "Date values are not consistently ISO calendar dates."
            elif len(strings) <= 20 and all(len(value) <= 200 for value in strings):
                field.type = "select"
                field.possibleValues = strings
                field.sampleValues = list(strings[:5])
            else:
                field.type = "text"
        fields.append(field)
    return sorted(fields, key=lambda field: (-field.coverage, field.value))
