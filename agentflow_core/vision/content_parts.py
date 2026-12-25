"""Helpers for inspecting OpenAI-style multimodal content-part lists.

The agent core carries multimodal user input as a list of content parts —
``{"type": "text", "text": ...}`` and ``{"type": "image_url", "image_url":
{...}}`` — on vision turns, or a plain ``str`` on text-only turns. These
helpers let text-only consumers extract the text portion and let
vision-aware consumers decide whether media is present.
"""

from typing import Any

# A durable reference to an uploaded image, resolved to pixels before each model request (see
# ``framework.file_inputs.attachment_images``).
ATTACHMENT_IMAGE_PART_TYPE = "attachment_image"

# Content-part ``type`` values that carry non-text media: the image reference, the provider ``image_url`` part and
# its Responses-API normalized form ``input_image`` (see ``framework.llm.litellm_service``).
MEDIA_PART_TYPES = frozenset({ATTACHMENT_IMAGE_PART_TYPE, "image_url", "input_image"})


def content_has_media(content: Any) -> bool:
    """Return True if a content-part list contains any non-text media part."""
    if not isinstance(content, list):
        return False
    return any(isinstance(part, dict) and part.get("type") in MEDIA_PART_TYPES for part in content)


def extract_text_from_content(content: Any) -> str:
    """Flatten user input into plain text for text-only consumers.

    A plain string passes through. A content-part list yields its text —
    bare-string parts and ``{"type": "text"}`` parts joined by blank lines,
    ignoring media parts — so an image-only list yields ``""`` and a base64
    payload never leaks into the text portion. Anything else falls back to
    ``str(content)`` so a malformed input surfaces rather than silently
    becoming empty.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                if part:
                    text_parts.append(part)
            elif isinstance(part, dict) and part.get("type") == "text":
                text = part.get("text")
                if isinstance(text, str) and text:
                    text_parts.append(text)
        return "\n\n".join(text_parts)
    return str(content)
