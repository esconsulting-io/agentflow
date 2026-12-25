"""
Vision Message Formatter

Handles creation of OpenAI-compatible vision messages with text and images.
"""

from typing import Any

from agentflow_core.context.attached_document import attached_document
from agentflow_core.context.document_rendering import render_attached_document
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.vision.file_status import is_ready_vision_file

logger = get_logger()


def _format_text_attachments(file_contents: list[dict[str, Any]], text: str) -> str:
    """Return ``text`` followed by each non-image attachment as an ``<attached_document>`` block."""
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
