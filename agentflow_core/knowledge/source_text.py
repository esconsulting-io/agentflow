"""Durable extracted text, published through the same atomic chunk projection as its original."""

from __future__ import annotations

from datetime import datetime
import hashlib
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator

from agentflow_core.knowledge.kb_source_objects import KBSourceObjectIntegrityError
from agentflow_core.storage.s3_service import get_s3_service
from agentflow_core.storage.source_keys import validate_kb_source_object_key
from agentflow_core.utils.validation import is_unpadded_str


class SourceTextReference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: Literal["extracted-text-v1"] = "extracted-text-v1"
    document_id: StrictStr = Field(min_length=1, max_length=255)
    original_key: StrictStr = Field(min_length=1, max_length=1000)
    original_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    processing_fingerprint: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    object_key: StrictStr = Field(min_length=1, max_length=1000)
    checksum_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: StrictInt = Field(gt=0)

    @field_validator("document_id")
    @classmethod
    def exact_document_id(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("document_id must be an exact identifier")
        return value


async def persist_source_text(
    *,
    tenant_id: str,
    kb_id: str,
    document_id: str,
    original_key: str,
    original_sha256: str,
    processing_fingerprint: str,
    content: str,
    expected_kb_created_at: datetime | None = None,
) -> SourceTextReference:
    """Upload one immutable extraction before its reference can become searchable."""
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Extracted source text must be non-empty")
    validate_kb_source_object_key(original_key, kb_id=kb_id)
    payload = content.encode("utf-8")
    # Validate the receipt before remote work. The returned key is validated again.
    reference = SourceTextReference(
        document_id=document_id,
        original_key=original_key,
        original_sha256=original_sha256,
        processing_fingerprint=processing_fingerprint,
        object_key=f"knowledge_bases/{kb_id}/extracted-{uuid4().hex}.txt",
        checksum_sha256=hashlib.sha256(payload).hexdigest(),
        size_bytes=len(payload),
    )
    returned_key = await get_s3_service(tenant_id).upload_bytes(
        payload,
        "knowledge_bases",
        kb_id,
        reference.object_key.rsplit("/", 1)[1],
        metadata={"kb_id": kb_id, "document_id": document_id, "source_text_version": reference.version},
        content_type="text/plain; charset=utf-8",
        expected_kb_created_at=expected_kb_created_at,
    )
    validate_kb_source_object_key(returned_key, kb_id=kb_id)
    if returned_key != reference.object_key:
        raise ValueError("Extracted source upload returned a different object identity")
    return reference


def validate_source_text(
    raw_reference: str,
    *,
    kb_id: str,
    document_id: str,
    original_key: str,
    original_sha256: str,
    processing_fingerprint: str,
) -> SourceTextReference:
    """Require the receipt to describe exactly the published original and processing policy."""
    try:
        reference = SourceTextReference.model_validate_json(raw_reference)
        if (
            reference.document_id != document_id
            or reference.original_key != original_key
            or reference.original_sha256 != original_sha256
            or reference.processing_fingerprint != processing_fingerprint
        ):
            raise ValueError("Extracted text receipt does not match its published original")
        validate_kb_source_object_key(reference.object_key, kb_id=kb_id)
        validate_kb_source_object_key(reference.original_key, kb_id=kb_id)
        if reference.object_key == reference.original_key:
            raise ValueError("Extracted text cannot replace the original object")
    except ValueError as exc:
        raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="invalid_metadata") from exc
    return reference
