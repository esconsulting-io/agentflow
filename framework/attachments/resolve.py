"""
Resolve attachment file IDs to uploadable payloads (base64-encoded content).

Used by tools that need to send files to external services (email attachments,
Slack file uploads, etc.).
"""

import asyncio
import base64
import mimetypes

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.attachments import get_attachment_metadata
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.services.s3_service import get_s3_service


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

    valid_ids = [fid for raw in file_ids if (fid := str(raw or "").strip())]
    if not valid_ids:
        return []

    s3_service = get_s3_service(tenant_id)
    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _resolve_one(file_id: str) -> dict[str, str]:
        async with sem:
            metadata = await get_attachment_metadata(file_id)
            if not metadata:
                raise ToolError(f"Attachment {file_id} not found", tool_name=tool_name)

            s3_key = metadata.get("s3_key")
            if not s3_key:
                raise ToolError(f"Attachment {file_id} is missing storage key", tool_name=tool_name)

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
