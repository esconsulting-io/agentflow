"""Strict access to authoritative knowledge-base source objects."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError

from framework.services.s3_service import get_s3_service, is_s3_object_missing_error

KBSourceObjectIntegrityReason = Literal[
    "missing_key",
    "invalid_key",
    "missing_object",
    "invalid_metadata",
    "invalid_content",
    "size_mismatch",
    "checksum_mismatch",
]


class KBSourceObjectIntegrityError(RuntimeError):
    """Raised when an indexed document has no readable authoritative source object."""

    def __init__(self, *, kb_id: str, document_id: str, reason: KBSourceObjectIntegrityReason) -> None:
        self.kb_id = kb_id
        self.document_id = document_id
        self.reason = reason
        super().__init__(f"KB source object integrity failure for {kb_id}/{document_id}: {reason}")


class KBSourceObjectTooLargeError(ValueError):
    """Raised before download when a source object exceeds a caller's byte limit."""

    def __init__(self, *, size: int, max_bytes: int) -> None:
        self.size = size
        self.max_bytes = max_bytes
        super().__init__(f"KB source object is too large to read directly ({size:,} bytes; limit {max_bytes:,} bytes)")


class KBSourceObjectStoreError(RuntimeError):
    """Raised when the authoritative object store cannot complete a source read."""

    def __init__(self, *, kb_id: str, document_id: str) -> None:
        self.kb_id = kb_id
        self.document_id = document_id
        super().__init__(f"KB source object store unavailable for {kb_id}/{document_id}")


@dataclass(frozen=True)
class KBSourceObject:
    """Authoritative source bytes and their validated S3 metadata."""

    key: str
    content: bytes
    size: int
    last_modified: Any | None
    content_type: str | None


class InvalidKBSourceObjectKeyError(ValueError):
    """Raised when a persisted key uses a fabricated URL/path shape that must never be stored."""


def validate_kb_source_object_key(value: str | None, *, kb_id: str) -> str:
    """Require the exact non-empty, trimmed S3 key persisted with every document.

    Rejects pre-#787 fabricated shapes that were string-synthesized without upload:
    URL-embedded keys (``knowledge_bases/{kb}/https://…``), empty path segments
    (``…//{path}``), and absolute filesystem path leaks (``/app/uploads/…``).
    """
    if not isinstance(kb_id, str) or not kb_id or kb_id != kb_id.strip() or "/" in kb_id:
        raise ValueError("KB id must be a non-empty, trimmed path segment")
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("KB source object key must be a non-empty, trimmed string")
    if "://" in value:
        raise InvalidKBSourceObjectKeyError("KB source object key must not embed a URL (upload returned keys only)")
    if "//" in value:
        raise InvalidKBSourceObjectKeyError("KB source object key must not contain empty path segments")
    if value.startswith("/") or "/app/uploads/" in value:
        raise InvalidKBSourceObjectKeyError("KB source object key must not embed a filesystem path")
    segments = value.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise InvalidKBSourceObjectKeyError(
            "KB source object key must not contain empty, current, or parent directory segments"
        )
    if segments[:2] != ["knowledge_bases", kb_id] or len(segments) < 3:
        raise InvalidKBSourceObjectKeyError(f"KB source object key must belong to knowledge_bases/{kb_id}/")
    if len(segments) >= 3 and segments[0] == "knowledge_bases":
        remainder = "/".join(segments[2:])
        if remainder.startswith(("Users/", "home/", "private/", "var/", "tmp/")):
            raise InvalidKBSourceObjectKeyError("KB source object key must not embed a filesystem path")
    return value


async def read_kb_source_object(
    *,
    tenant_id: str,
    kb_id: str,
    document_id: str,
    s3_key: str | None,
    max_bytes: int | None = None,
    expected_size_bytes: int | None = None,
    expected_checksum_sha256: str | None = None,
    s3_service_factory: Callable[[str], Any] | None = None,
) -> KBSourceObject:
    """Read one authoritative KB source object without indexed-content fallbacks."""
    try:
        source_key = validate_kb_source_object_key(s3_key, kb_id=kb_id)
    except InvalidKBSourceObjectKeyError as exc:
        raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="invalid_key") from exc
    except ValueError as exc:
        raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="missing_key") from exc

    source_store = (s3_service_factory or get_s3_service)(tenant_id)
    try:
        metadata = await source_store.get_file_metadata(source_key)
        raw_size = metadata.get("size") if isinstance(metadata, dict) else None
        if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 0:
            raise KBSourceObjectIntegrityError(
                kb_id=kb_id,
                document_id=document_id,
                reason="invalid_metadata",
            )
        if max_bytes is not None and raw_size > max_bytes:
            raise KBSourceObjectTooLargeError(size=raw_size, max_bytes=max_bytes)

        if expected_size_bytes is not None and raw_size != expected_size_bytes:
            raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="size_mismatch")
        content = await source_store.download_file(source_key, return_content=True)
    except ClientError as exc:
        if is_s3_object_missing_error(exc):
            raise KBSourceObjectIntegrityError(
                kb_id=kb_id,
                document_id=document_id,
                reason="missing_object",
            ) from exc
        raise KBSourceObjectStoreError(kb_id=kb_id, document_id=document_id) from exc
    except (BotoCoreError, ConnectionError, TimeoutError, OSError) as exc:
        raise KBSourceObjectStoreError(kb_id=kb_id, document_id=document_id) from exc

    if not isinstance(content, bytes):
        raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="invalid_content")
    content_size = len(content)
    if max_bytes is not None and content_size > max_bytes:
        raise KBSourceObjectTooLargeError(size=content_size, max_bytes=max_bytes)

    if content_size != raw_size:
        raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="size_mismatch")
    if expected_checksum_sha256 is not None and hashlib.sha256(content).hexdigest() != expected_checksum_sha256:
        raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="checksum_mismatch")

    raw_content_type = metadata.get("content_type")
    content_type = raw_content_type if isinstance(raw_content_type, str) and raw_content_type else None
    return KBSourceObject(
        key=source_key,
        content=content,
        size=content_size,
        last_modified=metadata.get("last_modified"),
        content_type=content_type,
    )
