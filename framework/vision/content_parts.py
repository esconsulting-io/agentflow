"""Helpers for inspecting OpenAI-style multimodal content-part lists.

The agent core carries multimodal user input as a list of content parts —
``{"type": "text", "text": ...}`` and ``{"type": "image_url", "image_url":
{...}}`` — on vision turns, or a plain ``str`` on text-only turns. These
helpers let text-only consumers extract the text portion and let
vision-aware consumers decide whether media is present and how large the
text portion is.
"""

from typing import Any

# Content-part ``type`` values that carry non-text media. ``image_url`` is the
# only media part the agent core produces today (see
# ``framework.vision.message_formatter.create_image_content``); ``input_image``
# is the Responses-API normalized form (see
# ``framework.llm.litellm_service``). Both are treated as media.
MEDIA_PART_TYPES = frozenset({"image_url", "input_image"})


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


def content_text_length(content: Any) -> int:
    """Total character count of the text portion of ``content``.

    Media parts contribute nothing — image payloads are base64/url blobs
    whose size is bounded elsewhere (``MAX_IMAGE_SIZE``) and must not count
    against a text-length cap.
    """
    return len(extract_text_from_content(content))
