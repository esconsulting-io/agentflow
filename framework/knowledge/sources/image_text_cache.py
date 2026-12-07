"""Immutable, original-scoped image transcriptions retained across ingestion retries."""

import asyncio
from datetime import datetime
import hashlib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError

from framework.knowledge.kb_source_objects import validate_kb_source_object_key
from framework.knowledge.source_files import SourceFileInput
from framework.knowledge.sources.image_text import ImageTextResult, image_text_prompt, transcribe_document_image
from framework.knowledge.sources.image_text_policy import ImageTextConfig, ImageTextExtractionError
from framework.services.s3_service import get_s3_service

_MAX_RECEIPT_BYTES = 1024 * 1024


class _ImageTextBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    tenant_id: StrictStr = Field(min_length=1)
    kb_id: StrictStr = Field(min_length=1)
    document_id: StrictStr = Field(min_length=1)
    original_key: StrictStr = Field(min_length=1)
    original_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    policy: ImageTextConfig
    prompt_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")


class _ImageTextReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: Literal["image-transcription-v1"] = "image-transcription-v1"
    binding: _ImageTextBinding
    image_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    text: StrictStr
    text_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    usage_event_key: StrictStr = Field(pattern=r"^llm_usage_[0-9a-f]{32}$")


class ImageTextCache:
    """One prefix listing, at most four concurrent receipt reads, one immutable write per new result."""

    def __init__(
        self,
        *,
        tenant_id: str,
        kb_id: str,
        source: SourceFileInput,
        config: ImageTextConfig,
        expected_kb_created_at: datetime | None = None,
    ):
        validate_kb_source_object_key(source.object_key, kb_id=kb_id)
        if source.checksum_sha256 is None:
            raise ValueError("Image transcription cache requires the admitted original checksum")
        self.binding = _ImageTextBinding(
            tenant_id=tenant_id,
            kb_id=kb_id,
            document_id=source.document_id,
            original_key=source.object_key,
            original_sha256=source.checksum_sha256,
            policy=config,
            prompt_sha256=hashlib.sha256(image_text_prompt(config).encode("utf-8")).hexdigest(),
        )
        digest = hashlib.sha256(self.binding.model_dump_json().encode("utf-8")).hexdigest()
        self.prefix = f"knowledge_bases/{kb_id}/image-transcriptions/{digest}/"
        self.store = get_s3_service(tenant_id)
        self.expected_kb_created_at = expected_kb_created_at
        self.results: dict[str, ImageTextResult] = {}

    def _key(self, digest: str) -> str:
        return f"{self.prefix}{digest}.json"

    async def _read(self, digest: str) -> ImageTextResult:
        payload = await self.store.download_bytes(self._key(digest), max_bytes=_MAX_RECEIPT_BYTES)
        try:
            receipt = _ImageTextReceipt.model_validate_json(payload)
        except ValidationError as exc:
            raise ImageTextExtractionError("Saved image transcription has an invalid receipt") from exc
        if (
            receipt.binding != self.binding
            or receipt.image_sha256 != digest
            or receipt.text_sha256 != hashlib.sha256(receipt.text.encode("utf-8")).hexdigest()
            or "[unreadable]" in receipt.text.lower()
        ):
            raise ImageTextExtractionError("Saved image transcription is invalid; reprocess the source")
        return ImageTextResult(receipt.text, receipt.image_sha256, receipt.usage_event_key)

    async def load(self, digests: set[str]) -> None:
        limit = (
            self.binding.policy.max_pages
            if self.binding.policy.version == "pdf-page-v1"
            else self.binding.policy.max_regions
        )
        if len(digests) > limit:
            raise ValueError("Image transcription cache exceeds the source processing budget")
        objects = await self.store.list_files(self.prefix, max_keys=limit + 1)
        if len(objects) > limit:
            raise ImageTextExtractionError("Saved image transcription inventory exceeds its processing budget")
        keys = {item["key"] for item in objects}
        retained = sorted(digest for digest in digests if self._key(digest) in keys)
        # S3 has no multi-object read. Only retained results are read, in bounded groups.
        for offset in range(0, len(retained), 4):
            group = retained[offset : offset + 4]
            results = await asyncio.gather(*(self._read(digest) for digest in group))
            self.results.update(zip(group, results, strict=True))

    async def transcribe(self, image: bytes) -> ImageTextResult:
        digest = hashlib.sha256(image).hexdigest()
        if digest in self.results:
            return self.results[digest]
        result = await transcribe_document_image(image, config=self.binding.policy, tenant_id=self.binding.tenant_id)
        receipt = _ImageTextReceipt(
            binding=self.binding,
            image_sha256=result.image_sha256,
            text=result.text,
            text_sha256=hashlib.sha256(result.text.encode("utf-8")).hexdigest(),
            usage_event_key=result.usage_event_key,
        )
        payload = receipt.model_dump_json().encode("utf-8")
        if len(payload) > _MAX_RECEIPT_BYTES or result.image_sha256 != digest:
            raise ImageTextExtractionError("Image transcription has an invalid receipt")
        created = await self.store.upload_bytes_if_absent(
            payload,
            self._key(digest),
            content_type="application/json",
            expected_kb_created_at=self.expected_kb_created_at,
        )
        if not created:
            result = await self._read(digest)
        self.results[digest] = result
        return result
