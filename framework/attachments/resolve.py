"""
Resolve attachment file IDs to uploadable payloads (base64-encoded content).

Used by tools that need to send files to external services (email attachments,
Slack file uploads, etc.).
"""

import asyncio
import base64
import mimetypes

from fastapi import HTTPException

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.attachments import get_attachment_metadata
from framework.context.tool_context import get_is_tenant_admin, get_tenant_id, get_user_id
from framework.exceptions import ToolError
from framework.services.access_control_service import require_conversation_access
from framework.services.s3_service import get_s3_service


def _metadata_conversation_id(metadata: dict) -> str | None:
    value = metadata.get("conversation_id")
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        return None
    return value if value == value.strip() else None


async def _require_attachment_context_access(metadata: dict, *, file_id: str, tool_name: str) -> None:
    """Authorize attachment use from request-scoped tool context."""
    if get_is_tenant_admin():
        return

    user_id = get_user_id()
    conversation_id = _metadata_conversation_id(metadata)
    if conversation_id:
        if not user_id:
            raise ToolError(f"Attachment {file_id} not found", tool_name=tool_name)
        try:
            await require_conversation_access(conversation_id, user_id)
        except HTTPException as exc:
            raise ToolError(f"Attachment {file_id} not found", tool_name=tool_name) from exc
        return

    if user_id and metadata.get("uploaded_by_user_id") == user_id:
        return

    raise ToolError(f"Attachment {file_id} not found", tool_name=tool_name)


async def resolve_file_attachments(
    file_ids: list[str],
    *,
    tool_name: str,
) -> list[dict[str, str]]:
    """Resolve file IDs to base64-encoded attachment payloads.

    Downloads each file from S3 and returns a list of dicts with:
    fileId, name, contentType, contentBase64.

    Args:
        file_ids: Attachment file IDs to resolve.
        tool_name: Calling tool name (for error messages).
    """
    if not file_ids:
        return []

    tenant_id = get_tenant_id()
    if not tenant_id:
        raise ToolError("Tenant context is required to resolve file attachments", tool_name=tool_name)

    valid_ids: list[str] = []
    for raw_file_id in file_ids:
        if not isinstance(raw_file_id, str):
            raise ToolError("file_ids entries must be strings", tool_name=tool_name)
        if not raw_file_id:
            raise ToolError("file_ids cannot contain empty values", tool_name=tool_name)
        stripped = raw_file_id.strip()
        if raw_file_id != stripped:
            if not stripped:
                raise ToolError("file_ids cannot contain empty values", tool_name=tool_name)
            raise ToolError("file_ids entries must be canonical, unpadded strings", tool_name=tool_name)
        valid_ids.append(raw_file_id)

    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _resolve_one(file_id: str) -> dict[str, str]:
        async with sem:
            metadata = await get_attachment_metadata(file_id)
            if not metadata:
                raise ToolError(f"Attachment {file_id} not found", tool_name=tool_name)
            await _require_attachment_context_access(metadata, file_id=file_id, tool_name=tool_name)

            s3_key = metadata.get("s3_key")
            if not s3_key:
                raise ToolError(f"Attachment {file_id} is missing storage key", tool_name=tool_name)

            s3_service = get_s3_service(tenant_id)
            content_bytes = await s3_service.download_file(s3_key, return_content=True)
            if not isinstance(content_bytes, (bytes, bytearray)):
                raise ToolError(f"Attachment {file_id} content could not be loaded", tool_name=tool_name)

            filename = str(metadata.get("original_name") or file_id)
            content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            return {
                "fileId": file_id,
                "name": filename,
                "contentType": content_type,
                "contentBase64": base64.b64encode(content_bytes).decode("utf-8"),
            }

    results = await asyncio.gather(*(_resolve_one(fid) for fid in valid_ids), return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            raise result
    return [r for r in results if not isinstance(r, BaseException)]
