from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.attachments import get_attachment_content
from framework.attachments.policy import validate_attachment_file_id
from framework.context.tool_context import get_tenant_id
from framework.llm.model_registry import supports_vision
from framework.prompts.context_aggregation import AttachedDocument
from framework.vision.message_formatter import create_image_content, is_ready_vision_file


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
        try:
            validated_ids.append(validate_attachment_file_id(raw_file_id))
        except ValueError as exc:
            raise ValueError(str(exc).replace("attachment file_id", "Attachment ID")) from exc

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
        if isinstance(result, BaseException):
            raise result
    return [r for r in results if not isinstance(r, BaseException)]


def attached_document(payload: Mapping[str, Any]) -> AttachedDocument:
    """Read one attachment payload from ``get_attachment_content`` into the record the prompt renders."""
    metadata = payload["metadata"]
    content = payload["content"]
    status = metadata["processing_status"]
    processing_error = metadata["processing_error"]
    for field_name, value in (
        ("file_id", metadata["file_id"]),
        ("original_name", metadata["original_name"]),
        ("file_type", metadata["file_type"]),
        ("processing_status", status),
        ("text", content["text"]),
        ("summary", content["summary"]),
    ):
        if not isinstance(value, str):
            raise ValueError(f"Attachment payload field {field_name!r} must be a string")
    if processing_error is not None and (not isinstance(processing_error, str) or not processing_error):
        raise ValueError("Attachment payload field 'processing_error' must be a non-empty string or null")
    preview_truncated = metadata["content_preview_truncated"]
    if not isinstance(preview_truncated, bool):
        raise ValueError("Attachment payload field 'content_preview_truncated' must be a boolean")
    # ``structured`` is parser-specific (page_count, slide_count, title, ...) and absent for some parsers.
    structured = content.get("structured")
    page_count = structured.get("page_count") if isinstance(structured, dict) else None
    return AttachedDocument(
        file_id=metadata["file_id"],
        filename=metadata["original_name"],
        file_type=metadata["file_type"],
        status=status,
        processing_error=processing_error,
        text=content["text"] or content["summary"],
        page_count=page_count if isinstance(page_count, int) else None,
        preview_truncated=preview_truncated,
    )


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
    if not has_images or not model or not supports_vision(model):
        return enriched_text

    content_parts: list[dict[str, Any]] = [{"type": "text", "text": enriched_text}]
    for fc in file_contents:
        if not is_ready_vision_file(fc):
            continue
        image_part = create_image_content(fc.get("vision_image"), image_detail or "auto")
        if image_part:
            content_parts.append(image_part)
    return content_parts
