from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from agentflow_core.attachment_policy import validate_attachment_file_id
from agentflow_core.attachments import get_attachment_content
from agentflow_core.config.settings import DEFAULT_CONCURRENCY_LIMIT
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.file_inputs.attachment_images import ImageDetail, attachment_image_part
from agentflow_core.utils.async_tasks import bounded_gather
from agentflow_core.vision.file_status import is_ready_vision_file


async def gather_attachment_contents(
    attachment_ids: list[str] | None,
    *,
    authorize_file_id: Callable[[str], Awaitable[Any]] | None = None,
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
    async def _fetch(file_id: str) -> dict[str, Any]:
        authorized_metadata = authorized_metadata_by_file_id.get(file_id) if authorized_metadata_by_file_id else None
        if authorize_file_id is not None:
            authorization_result = await authorize_file_id(file_id)
            if isinstance(authorization_result, dict):
                authorized_metadata = authorization_result
        content = await get_attachment_content(
            file_id,
            tenant=tenant_id,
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

    # The first failure (by input order) is raised once the running fetches settle.
    return await bounded_gather(*(_fetch(fid) for fid in validated_ids), max_concurrent=DEFAULT_CONCURRENCY_LIMIT)


def build_user_content(
    enriched_text: str,
    file_contents: list[dict[str, Any]],
    image_detail: ImageDetail,
) -> str | list[dict[str, Any]]:
    """Build the user-message content for the LLM: the enriched text plus one reference part per ready image.

    The caller has already enriched ``enriched_text`` with KB results, entity context, file DOCUMENT tags and
    archival memory. Image references resolve to pixels (or to an explicit text part for a model that cannot view
    images) at each model request; see ``framework.file_inputs.attachment_images``.
    """
    image_parts = [
        attachment_image_part(content["metadata"]["file_id"], content["metadata"]["original_name"], image_detail)
        for content in file_contents
        if is_ready_vision_file(content)
    ]
    if not image_parts:
        return enriched_text
    return [{"type": "text", "text": enriched_text}, *image_parts]
