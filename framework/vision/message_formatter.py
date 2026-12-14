"""
Vision Message Formatter

Handles creation of OpenAI-compatible vision messages with text and images.
"""

from typing import Any

from framework.image_formats import VISION_FILE_TYPES
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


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


def _format_text_attachments(file_contents: list[dict[str, Any]], text: str) -> str:
    """Return ``text`` followed by each non-image attachment as an ``<attached_document>`` block."""
    # Lazy: both modules import this one (attachments directly; context_aggregation via runtime_context).
    from framework.execution.attachments import (  # noqa: PLC0415  # LAYER-1: cycle via framework.execution.attachments
        attached_document,
    )
    from framework.prompts.context_aggregation import (  # noqa: PLC0415  # LAYER-1: cycle via framework.prompts.context_aggregation
        render_attached_document,
    )

    documents = (render_attached_document(attached_document(content)) for content in file_contents)
    return "\n\n".join(part for part in (text, *documents) if part)


def create_vision_message(
    text: str,
    file_contents: list[dict[str, Any]],
    image_detail: str = "auto",
) -> str | list[dict[str, Any]]:
    """
    Create vision-model message content for text plus attachments.

    Args:
        text: Text message content
        file_contents: List of file attachments with metadata
        image_detail: Detail level for images ("low", "high", "auto")

    Returns:
        Formatted text when no attachment is a ready image, otherwise a list of content parts
    """
    image_attachments = [content for content in file_contents if is_ready_vision_file(content)]
    if not image_attachments:
        return _format_text_attachments(file_contents, text)

    text_attachments = [content for content in file_contents if not is_ready_vision_file(content)]
    if text_attachments:
        text += f"\n\n{_format_text_attachments(text_attachments, '')}"

    content_parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for file_content in image_attachments:
        image_content = create_image_content(file_content.get("vision_image"), image_detail)
        content_parts.append(
            image_content
            if image_content is not None
            else {
                "type": "text",
                "text": "An attached image could not be prepared and was not supplied. Do not describe it.",
            }
        )
    return content_parts


def create_image_content(vision_image: dict[str, Any] | None, detail_level: str = "auto") -> dict[str, Any] | None:
    """
    Create an image content part for the OpenAI vision API.

    Args:
        vision_image: Image payload with a ``url`` data URL and an optional chosen ``detail``
        detail_level: Detail level ("low", "high", "auto"); "auto" keeps the payload's detail

    Returns:
        Image content dict, or None when there is no usable payload
    """
    if not isinstance(vision_image, dict):
        logger.warning("Image attachment has no vision image payload", event="vision.image.payload_missing")
        return None

    url = vision_image.get("url")
    if not isinstance(url, str) or not url:
        logger.warning("Image attachment vision payload has no data URL", event="vision.image.data_url_missing")
        return None

    detail = detail_level if detail_level in ["low", "high"] else vision_image.get("detail")
    if detail not in ["low", "high"]:
        detail = "low"

    return {"type": "image_url", "image_url": {"url": url, "detail": detail}}
