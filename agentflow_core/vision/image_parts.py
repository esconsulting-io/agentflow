"""Identify image parts when budgeting conversation history."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from agentflow_core.vision.content_parts import ATTACHMENT_IMAGE_PART_TYPE

IMAGE_TOKEN_ESTIMATE = 1_600


def is_attachment_image_part(part: Any) -> bool:
    return isinstance(part, Mapping) and part.get("type") == ATTACHMENT_IMAGE_PART_TYPE


def attachment_image_parts(content: Any) -> list[dict[str, Any]]:
    """The image reference parts of one message content, as stored."""
    return [dict(part) for part in content if is_attachment_image_part(part)] if isinstance(content, list) else []


def count_attachment_images(messages: Iterable[Mapping[str, Any]]) -> int:
    return sum(len(attachment_image_parts(message.get("content"))) for message in messages)


def without_attachment_images(message: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of ``message`` without its image references, for counting the rest with a tokenizer."""
    content = message.get("content")
    if not isinstance(content, list):
        return dict(message)
    return {**message, "content": [part for part in content if not is_attachment_image_part(part)]}
