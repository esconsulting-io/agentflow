from __future__ import annotations

import asyncio
from typing import Any

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.attachments import get_attachment_content
from framework.context.tool_context import get_tenant_id
from framework.vision import create_vision_message, supports_vision_model


async def gather_attachment_contents(attachment_ids: list[str] | None) -> list[dict[str, Any]]:
    """Fetch attachment payloads for the provided IDs with strict validation."""
    if not attachment_ids:
        return []

    tenant_id = get_tenant_id()
    if not tenant_id:
        raise ValueError("Tenant context is required to resolve attachments")

    # Validate IDs synchronously first
    validated_ids: list[str] = []
    for raw_file_id in attachment_ids:
        if not isinstance(raw_file_id, str):
            raise ValueError("Attachment IDs must be strings")
        file_id = raw_file_id.strip()
        if not file_id:
            raise ValueError("Attachment IDs cannot be empty")
        validated_ids.append(file_id)

    # Fetch all attachments concurrently with bounded concurrency
    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _fetch(file_id: str) -> dict[str, Any]:
        async with sem:
            content = await get_attachment_content(file_id, tenant=tenant_id)
            if content is None:
                raise ValueError(f"Attachment not found or unavailable: {file_id}")
            if not isinstance(content, dict):
                raise ValueError(f"Attachment payload must be an object: {file_id}")
            if not isinstance(content.get("metadata"), dict):
                raise ValueError(f"Attachment payload missing metadata: {file_id}")
            if "content" not in content:
                raise ValueError(f"Attachment payload missing content: {file_id}")
            return content

    results = await asyncio.gather(*(_fetch(fid) for fid in validated_ids), return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            raise result
    return [r for r in results if not isinstance(r, BaseException)]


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
        text_parts = [p["text"] for p in enhanced_content if isinstance(p, dict) and p.get("type") == "text"]
        enhanced_message = "\n".join(text_parts)
        if has_images:
            enhanced_message += "\n\n[Note: This message includes image attachments]"
        return enhanced_message, vision_message_parts

    return str(enhanced_content), None
