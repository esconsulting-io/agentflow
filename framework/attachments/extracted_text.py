"""Attachment text extracted once and stored next to the original.

Ingestion parses an upload once and stores the result as an immutable S3 object whose key is the original's object
key plus the original's SHA-256 checksum, the same identity the slide-deck assets use. Every read returns that object,
so the bounded preview (chat turns, prompt preview, the viewer) and the full text (``read_attachment`` pages and
attachment text search) come from one extraction and never re-run a parser or a vision call.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from framework.attachments.parsers import (
    AttachmentParseError,
    DocxParser,
    ExcelParser,
    ImageParser,
    MediaParser,
    PDFParser,
    PowerPointParser,
    get_parser,
    preview_full_document,
)
from framework.services.s3_service import S3Service, is_s3_object_missing_error

EXTRACTED_TEXT_VERSION = "text-v1"
EXTRACTED_TEXT_SUFFIX = f".{EXTRACTED_TEXT_VERSION}.json"
# Full text of a 100 MiB original can render larger than the original (spreadsheets); this bounds one stored object.
MAX_EXTRACTED_TEXT_BYTES = 256 * 1024 * 1024
# Exports and requested inspection images are stored without a vision description; consumers read their pixels.
METADATA_ONLY_IMAGE_SOURCES = frozenset({"chart_png", "artifact_image"})


class StoredExtraction(BaseModel):
    """The text extracted from one original: its bounded preview and its complete text."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    original_key: StrictStr = Field(min_length=1)
    original_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    preview_text: StrictStr
    preview_truncated: StrictBool
    summary: StrictStr
    structured: dict[str, Any] | None
    full_text: StrictStr

    def preview_content(self) -> dict[str, Any]:
        """The bounded content shape chat context, prompt preview and the viewer render."""
        return {
            "text": self.preview_text,
            "summary": self.summary,
            "structured": self.structured,
            "content_preview_truncated": self.preview_truncated,
        }

    def full_content(self) -> dict[str, Any]:
        """The complete-text content shape paged reads and text search use."""
        return {"text": self.full_text, "summary": self.summary, "structured": self.structured}


def extracted_text_key(original_key: str, original_sha256: str) -> str:
    """The S3 key of the stored extraction of the original at ``original_key`` with checksum ``original_sha256``."""
    if len(original_sha256) != 64 or any(char not in "0123456789abcdef" for char in original_sha256):
        raise ValueError("Attachment original checksum must be a SHA-256 hex digest")
    return original_key + "." + original_sha256 + EXTRACTED_TEXT_SUFFIX


def file_sha256(file_path: str) -> str:
    """The SHA-256 hex digest of a local file."""
    with Path(file_path).open("rb") as original:
        return hashlib.file_digest(original, "sha256").hexdigest()


async def extract_attachment_text(
    file_path: str, *, original_key: str, original_sha256: str, file_name: str, source: str | None
) -> StoredExtraction:
    """Build the preview/full snapshot, sharing document extraction and bounded tabular previews.

    Images and media have no fuller text than their preview, so their parser runs once; for an uploaded image that
    single run is the upload-time vision description. ``chart_png`` and ``artifact_image`` images keep metadata only.
    """
    parser = get_parser(file_path)
    if source in METADATA_ONLY_IMAGE_SOURCES:
        if not isinstance(parser, ImageParser):
            raise ValueError(f"{source} source requires an image upload, got {Path(file_name).suffix.lower()}")
        preview = await parser.parse_metadata_only_async(file_path, file_name)
        full_text = preview["text"]
    elif isinstance(parser, ExcelParser):
        preview, full_text = await parser.parse_snapshot(file_path)
    elif isinstance(parser, (DocxParser, PowerPointParser, PDFParser)):
        full = await parser.parse_full(file_path)
        full_text = full["text"]
        preview = preview_full_document(full)
    else:
        preview = await parser.parse(file_path)
        if isinstance(parser, (ImageParser, MediaParser)):
            full_text = preview["text"]
        else:
            full_text = (await parser.parse_full(file_path))["text"]
    return StoredExtraction(
        original_key=original_key,
        original_sha256=original_sha256,
        preview_text=preview["text"],
        preview_truncated=preview.get("content_preview_truncated", False),
        summary=preview["summary"],
        structured=preview.get("structured"),
        full_text=full_text,
    )


async def load_extraction(service: S3Service, original_key: str, original_sha256: str) -> StoredExtraction | None:
    """Read the stored extraction of an original; ``None`` only when no object has been stored."""
    try:
        payload = await service.download_bytes(
            extracted_text_key(original_key, original_sha256), max_bytes=MAX_EXTRACTED_TEXT_BYTES
        )
    except Exception as exc:
        if is_s3_object_missing_error(exc):
            return None
        raise
    extraction = await asyncio.to_thread(StoredExtraction.model_validate_json, payload)
    if extraction.original_key != original_key or extraction.original_sha256 != original_sha256:
        raise ValueError("Stored attachment text does not match its original")
    return extraction


async def store_extraction(service: S3Service, extraction: StoredExtraction) -> StoredExtraction:
    """Store an extraction unless one already exists, and return the stored one.

    The write is create-only, so concurrent first reads of one original keep a single object: the loser returns the
    winner's extraction instead of its own.
    """
    payload = (await asyncio.to_thread(extraction.model_dump_json)).encode("utf-8")
    if len(payload) > MAX_EXTRACTED_TEXT_BYTES:
        raise AttachmentParseError("Extracted attachment text exceeds the storage limit")
    key = extracted_text_key(extraction.original_key, extraction.original_sha256)
    created = await service.upload_bytes_if_absent(payload, key, content_type="application/json")
    # Deletion removes the original before its derivatives; this also covers a write that finishes after it ran.
    if not await service.file_exists(extraction.original_key):
        await service.delete_file(key)
        raise FileNotFoundError("The attachment original was removed while its text was being stored")
    if created:
        return extraction
    winner = await load_extraction(service, extraction.original_key, extraction.original_sha256)
    if winner is None:
        raise RuntimeError("Stored attachment text was not retained")
    return winner


__all__ = [
    "EXTRACTED_TEXT_SUFFIX",
    "MAX_EXTRACTED_TEXT_BYTES",
    "METADATA_ONLY_IMAGE_SOURCES",
    "StoredExtraction",
    "extract_attachment_text",
    "extracted_text_key",
    "file_sha256",
    "load_extraction",
    "store_extraction",
]
