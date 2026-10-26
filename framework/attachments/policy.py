"""Shared attachment limits and processing-state vocabulary."""

from typing import Final, Literal
import uuid

# Binary units match multipart admission and the public client policy.
MAX_ATTACHMENT_FILE_SIZE_BYTES: Final = 100 * 1024 * 1024
MAX_ATTACHMENT_FILE_COUNT: Final = 25
MAX_ATTACHMENT_CONTEXT_TOKENS: Final = 50_000

AttachmentProcessingStatus = Literal["processing", "ready", "unavailable"]

ATTACHMENT_STATUS_PROCESSING: Final = "processing"
ATTACHMENT_STATUS_READY: Final = "ready"
ATTACHMENT_STATUS_UNAVAILABLE: Final = "unavailable"

ATTACHMENT_ERROR_PARSE_FAILED: Final = "parse_failed"
ATTACHMENT_ERROR_PROCESSING_FAILED: Final = "processing_failed"
ATTACHMENT_ERROR_IMAGE_TOO_LARGE_FOR_VISION: Final = "image_too_large_for_vision"


def attachment_policy_payload() -> dict[str, int]:
    """Return the public upload/context limits for clients."""
    return {
        "max_file_size_bytes": MAX_ATTACHMENT_FILE_SIZE_BYTES,
        "max_file_count": MAX_ATTACHMENT_FILE_COUNT,
        "max_context_tokens_per_file": MAX_ATTACHMENT_CONTEXT_TOKENS,
    }


def validate_attachment_file_id(value: str) -> str:
    """Require the canonical UUID format used by persisted attachments."""
    if not isinstance(value, str):
        raise ValueError("attachment file_id must be a string")
    if not value:
        raise ValueError("attachment file_id is required")
    if value != value.strip():
        raise ValueError("attachment file_id cannot include surrounding whitespace")
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise ValueError("attachment file_id must be a canonical UUID") from exc
    if str(parsed) != value:
        raise ValueError("attachment file_id must be a canonical UUID")
    return value


__all__ = [
    "ATTACHMENT_ERROR_PARSE_FAILED",
    "ATTACHMENT_ERROR_PROCESSING_FAILED",
    "ATTACHMENT_ERROR_IMAGE_TOO_LARGE_FOR_VISION",
    "ATTACHMENT_STATUS_PROCESSING",
    "ATTACHMENT_STATUS_READY",
    "ATTACHMENT_STATUS_UNAVAILABLE",
    "AttachmentProcessingStatus",
    "MAX_ATTACHMENT_CONTEXT_TOKENS",
    "MAX_ATTACHMENT_FILE_COUNT",
    "MAX_ATTACHMENT_FILE_SIZE_BYTES",
    "attachment_policy_payload",
    "validate_attachment_file_id",
]
