from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.attachments import get_attachment_content
from framework.context.tool_context import get_tenant_id
from framework.vision import supports_vision_model
from framework.vision.message_formatter import create_image_content, is_vision_file


async def gather_attachment_contents(
    attachment_ids: list[str] | None,
    *,
    authorize_file_id: Callable[[str], Awaitable[Any]] | None = None,
    include_vision_image: bool = False,
    authorized_metadata_by_file_id: Mapping[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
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
        if not raw_file_id:
            raise ValueError("Attachment IDs cannot be empty")
        stripped = raw_file_id.strip()
        if raw_file_id != stripped:
            if not stripped:
                raise ValueError("Attachment IDs cannot be empty")
            raise ValueError("Attachment IDs must be canonical, unpadded strings")
        validated_ids.append(raw_file_id)

    # Fetch all attachments concurrently with bounded concurrency
    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _fetch(file_id: str) -> dict[str, Any]:
        async with sem:
            authorized_metadata = (
                authorized_metadata_by_file_id.get(file_id) if authorized_metadata_by_file_id else None
            )
            if authorize_file_id is not None:
                authorization_result = await authorize_file_id(file_id)
                if isinstance(authorization_result, dict):
                    authorized_metadata = authorization_result
            content = await get_attachment_content(
                file_id,
                tenant=tenant_id,
                include_vision_image=include_vision_image,
                metadata=authorized_metadata,
            )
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


def build_user_content(
    enriched_text: str,
    file_contents: list[dict[str, Any]],
    model: str | None,
    image_detail: str | None,
    has_images: bool,
) -> str | list[dict[str, Any]]:
    """Build the final user-message content for the LLM.

    The caller has already enriched ``enriched_text`` with KB results,
    entity context, file DOCUMENT tags, and archival memory.  This
    function only needs to decide the *format*:

    - No images → return the enriched text string as-is.
    - Images + vision model → wrap the enriched text as a text
      content-part and append image-URL content-parts.
    """
    if not has_images or not model or not supports_vision_model(model):
        return enriched_text

    content_parts: list[dict[str, Any]] = [{"type": "text", "text": enriched_text}]
    for fc in file_contents:
        if not is_vision_file(fc):
            continue
        image_part = create_image_content(fc, image_detail or "auto")
        if image_part:
            content_parts.append(image_part)
    return content_parts
