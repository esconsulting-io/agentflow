from __future__ import annotations

from typing import Any

from framework.attachments import get_attachment_content
from framework.vision import create_vision_message, supports_vision_model


async def gather_attachment_contents(attachment_ids: list[str] | None) -> list[dict[str, Any]]:
    """Fetch attachment payloads for the provided IDs, skipping missing attachments."""
    if not attachment_ids:
        return []

    file_contents: list[dict[str, Any]] = []
    for file_id in attachment_ids:
        content = await get_attachment_content(file_id)
        if content:
            file_contents.append(content)
    return file_contents


def format_message_with_attachments(
    *,
    message: str,
    file_contents: list[dict[str, Any]],
    model_override: str | None,
    image_detail: str | None,
    has_images: bool,
) -> tuple[str, list[dict[str, Any]] | None]:
    """
    Format message content with attachments, returning:
    - enhanced_message: a text form used for search/context and conversation storage
    - vision_message_parts: OpenAI vision content parts (if vision formatting was produced)
    """
    if not file_contents:
        return message, None

    using_vision = bool(model_override) and supports_vision_model(model_override)
    enhanced_content = create_vision_message(
        message,
        file_contents,
        using_vision,
        image_detail or "auto",
    )

    if isinstance(enhanced_content, list):
        vision_message_parts = enhanced_content
        text_parts = [
            p["text"]
            for p in enhanced_content
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        enhanced_message = "\n".join(text_parts)
        if has_images:
            enhanced_message += "\n\n[Note: This message includes image attachments]"
        return enhanced_message, vision_message_parts

    return str(enhanced_content), None


