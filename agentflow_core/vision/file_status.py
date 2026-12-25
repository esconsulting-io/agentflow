"""Classify vision attachments without loading message rendering."""

from typing import Any

from agentflow_core.image_formats import VISION_FILE_TYPES


def is_vision_attachment_metadata(metadata: dict[str, Any]) -> bool:
    """Return True if attachment metadata declares an image file type."""
    return str(metadata.get("file_type") or "").lower() in VISION_FILE_TYPES


def is_vision_file(file_content: dict[str, Any]) -> bool:
    """Return True if the attachment metadata declares an image file type."""
    metadata = file_content.get("metadata", {})
    return isinstance(metadata, dict) and is_vision_attachment_metadata(metadata)


def is_ready_vision_file(file_content: dict[str, Any]) -> bool:
    """Return True when an image attachment is ready to send to a vision model."""
    metadata = file_content.get("metadata", {})
    if not isinstance(metadata, dict):
        return False
    processing_status = metadata.get("processing_status") or (
        "processing" if metadata.get("processing", False) else "ready"
    )
    return processing_status == "ready" and is_vision_file(file_content)
