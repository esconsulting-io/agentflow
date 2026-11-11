"""
Vision Message Formatter

Handles creation of OpenAI-compatible vision messages with text and images.
"""

from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.vision.image_utils import (
    determine_detail_level,
    encode_image_to_base64,
    get_image_mime_type,
    validate_image_file,
)
from framework.vision.types import VISION_FILE_TYPES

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


def _create_transient_image_content(file_content: dict[str, Any], detail_level: str) -> dict[str, Any] | None:
    vision_image = file_content.get("vision_image")
    if not isinstance(vision_image, dict):
        return None

    url = vision_image.get("url")
    if not isinstance(url, str) or not url:
        return None

    detail = detail_level if detail_level in ["low", "high"] else vision_image.get("detail")
    if detail not in ["low", "high"]:
        detail = "low"

    return {"type": "image_url", "image_url": {"url": url, "detail": detail}}


def _format_text_attachments(file_contents: list[dict[str, Any]], text: str) -> str:
    """Return ``text`` followed by each non-image attachment as an ``<attached_document>`` block."""
    # Lazy: both modules import this one (attachments directly; context_aggregation via runtime_context).
    from framework.execution.attachments import attached_document
    from framework.prompts.context_aggregation import render_attached_document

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
        image_content = create_image_content(file_content, image_detail)
        if image_content:
            content_parts.append(image_content)
    return content_parts


def create_image_content(file_content: dict[str, Any], detail_level: str = "auto") -> dict[str, Any] | None:
    """
    Create image content part for OpenAI vision API.

    Args:
        file_content: File attachment content with metadata
        detail_level: Detail level ("low", "high", "auto")

    Returns:
        Image content dict or None if error
    """
    try:
        transient_content = _create_transient_image_content(file_content, detail_level)
        if transient_content:
            return transient_content

        file_path = file_content.get("metadata", {}).get("file_path", "")
        if not file_path or not validate_image_file(file_path):
            logger.warning(f"Invalid image file: {file_path}")
            return None

        base64_image = encode_image_to_base64(file_path)
        if not base64_image:
            return None

        return {
            "type": "image_url",
            "image_url": {
                "url": f"data:{get_image_mime_type(file_path)};base64,{base64_image}",
                "detail": determine_detail_level(file_path, detail_level),
            },
        }

    except (ValueError, OSError) as e:
        logger.error(f"Error processing image attachment: {e}")
        return None
