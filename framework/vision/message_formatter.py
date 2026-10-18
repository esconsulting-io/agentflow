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
    is_image_url,
    validate_image_file,
)
from framework.vision.types import VISION_FILE_TYPES, ImageContentPart, TextContentPart, VisionMessageContent

logger = get_logger()


def _normalized_file_type(file_content: dict[str, Any]) -> str:
    metadata = file_content.get("metadata", {})
    if not isinstance(metadata, dict):
        return ""
    return str(metadata.get("file_type") or "").lower()


def is_vision_file(file_content: dict[str, Any]) -> bool:
    """Return True if the attachment metadata declares an image file type."""
    return _normalized_file_type(file_content) in VISION_FILE_TYPES


def is_ready_vision_file(file_content: dict[str, Any]) -> bool:
    """Return True when an image attachment is ready to send to a vision model."""
    metadata = file_content.get("metadata", {})
    if not isinstance(metadata, dict):
        return False
    processing_status = metadata.get("processing_status") or (
        "processing" if metadata.get("processing", False) else "ready"
    )
    return processing_status == "ready" and is_vision_file(file_content)


def _create_transient_image_content(file_content: dict[str, Any], detail_level: str) -> ImageContentPart | None:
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


def create_vision_message(
    text: str,
    file_contents: list[dict[str, Any]],
    has_vision_model: bool,
    image_detail: str = "auto",
) -> VisionMessageContent:
    """
    Create message content for vision models when images are present.

    Args:
        text: Text message content
        file_contents: List of file attachments with metadata
        has_vision_model: Whether using a vision-capable model
        image_detail: Detail level for images ("low", "high", "auto")

    Returns:
        String for fallback or list of content parts for vision
    """
    # Check if we have images and can use vision
    has_images = any(is_ready_vision_file(content) for content in file_contents)

    if not has_vision_model or not has_images:
        # Fallback to text-based formatting for non-vision models or no images
        from framework.prompts import format_file_attachments, format_single_file_attachment

        if len(file_contents) == 1:
            return format_single_file_attachment(file_contents[0], text)
        else:
            return format_file_attachments(file_contents, text)

    # Create vision-compatible message content
    content_parts: list[TextContentPart | ImageContentPart] = [{"type": "text", "text": text}]

    # Group attachments by type
    image_attachments = []
    text_attachments = []

    for file_content in file_contents:
        if is_ready_vision_file(file_content):
            image_attachments.append(file_content)
        else:
            text_attachments.append(file_content)

    # Process all images with the specified detail level
    for file_content in image_attachments:
        image_content = create_image_content(file_content, image_detail)
        if image_content:
            content_parts.append(image_content)

    # Add text attachments using existing formatting
    if text_attachments:
        from framework.prompts import format_file_attachments, format_single_file_attachment

        if len(text_attachments) == 1:
            text_content = format_single_file_attachment(text_attachments[0], "")
        else:
            text_content = format_file_attachments(text_attachments, "")

        # Append to the existing text content
        content_parts[0]["text"] += f"\n\n{text_content}"

    return content_parts


def create_image_content(file_content: dict[str, Any], detail_level: str = "auto") -> ImageContentPart | None:
    """
    Create image content part for OpenAI vision API.

    Args:
        file_content: File attachment content with metadata
        detail_level: Detail level ("low", "high", "auto")

    Returns:
        Image content dict or None if error
    """
    try:
        metadata = file_content.get("metadata", {})

        transient_content = _create_transient_image_content(file_content, detail_level)
        if transient_content:
            return transient_content

        # Check if this is a URL reference first
        url = metadata.get("url")
        if url and is_image_url(url):
            # URL-based image
            detail = detail_level if detail_level in ["low", "high"] else "low"
            return {"type": "image_url", "image_url": {"url": url, "detail": detail}}

        # File-based image
        file_path = metadata.get("file_path", "")
        if not file_path or not validate_image_file(file_path):
            logger.warning(f"Invalid image file: {file_path}")
            return None

        # Encode image to base64
        base64_image = encode_image_to_base64(file_path)
        if not base64_image:
            return None

        # Get MIME type
        mime_type = get_image_mime_type(file_path)

        # Determine detail level
        determined_detail = determine_detail_level(file_path, detail_level)

        return {
            "type": "image_url",
            "image_url": {
                "url": f"data:{mime_type};base64,{base64_image}",
                "detail": determined_detail,
            },
        }

    except (ConnectionError, TimeoutError, ValueError, OSError) as e:
        logger.error(f"Error processing image attachment: {e}")
        return None
