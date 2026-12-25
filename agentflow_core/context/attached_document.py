"""Project stored file content onto the attached document contract."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentflow_core.context.document_rendering import AttachedDocument


def attached_document(payload: Mapping[str, Any]) -> AttachedDocument:
    """Read one attachment payload from ``get_attachment_content`` into the record the prompt renders."""
    metadata = payload["metadata"]
    content = payload["content"]
    status = metadata["processing_status"]
    processing_error = metadata["processing_error"]
    for field_name, value in (
        ("file_id", metadata["file_id"]),
        ("original_name", metadata["original_name"]),
        ("file_type", metadata["file_type"]),
        ("processing_status", status),
        ("text", content["text"]),
        ("summary", content["summary"]),
    ):
        if not isinstance(value, str):
            raise ValueError(f"Attachment payload field {field_name!r} must be a string")
    if processing_error is not None and (not isinstance(processing_error, str) or not processing_error):
        raise ValueError("Attachment payload field 'processing_error' must be a non-empty string or null")
    preview_truncated = metadata["content_preview_truncated"]
    if not isinstance(preview_truncated, bool):
        raise ValueError("Attachment payload field 'content_preview_truncated' must be a boolean")
    # ``structured`` is parser-specific (page_count, slide_count, title, ...) and absent for some parsers.
    structured = content.get("structured")
    page_count = structured.get("page_count") if isinstance(structured, dict) else None
    return AttachedDocument(
        file_id=metadata["file_id"],
        filename=metadata["original_name"],
        file_type=metadata["file_type"],
        status=status,
        processing_error=processing_error,
        text=content["text"] or content["summary"],
        page_count=page_count if isinstance(page_count, int) else None,
        preview_truncated=preview_truncated,
    )
