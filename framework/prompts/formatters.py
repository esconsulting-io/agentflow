"""
Formatting functions for prompt content.

This module provides functions for formatting documents and other content
for inclusion in prompts.
"""

from typing import Any

from framework.prompts.system_context import escape_context_body
from framework.prompts.utils import xml_attr


def format_file_documents(file_contents: list[dict[str, Any]], max_preview: int = 200) -> str:
    """
    Format file attachments for inclusion in prompts.

    Args:
        file_contents: List of file content dicts with 'metadata' and 'content' keys.
        max_preview: Maximum length of content preview.

    Returns:
        Formatted file documents string.
    """
    if not file_contents:
        return "<file_content_empty>No files provided.</file_content_empty>"

    formatted = []
    for i, file_info in enumerate(file_contents, 1):
        metadata = file_info.get("metadata", {})
        content = file_info.get("content", {})

        filename = metadata.get("original_name", "unknown")
        file_id = metadata.get("file_id", "unknown")
        processing_status = metadata.get("processing_status") or (
            "processing" if metadata.get("processing", False) else "ready"
        )

        if processing_status != "ready":
            text = metadata.get("processing_error") or metadata.get("summary") or "Content is unavailable."
        else:
            text = content.get("text", "")

        preview = text[:max_preview] + ("..." if len(text) > max_preview else "")
        status_attr = f' status="{xml_attr(processing_status)}"' if processing_status != "ready" else ""

        formatted.append(
            f'<file_document index="{i}" id="{xml_attr(file_id)}" file="{xml_attr(filename)}" type="file"'
            f"{status_attr}>{escape_context_body(preview)}</file_document>"
        )

    return "\n".join(formatted)


def format_file_attachments(file_contents: list[dict[str, Any]], text: str) -> str:
    """Return the user's message followed by a formatted listing of the file attachments.

    Used by the vision path when attachments are sent as text rather than images.
    """
    files_block = format_file_documents(file_contents)
    if text:
        return f"{text}\n\n{files_block}"
    return files_block


__all__ = [
    "format_file_documents",
    "format_file_attachments",
]
