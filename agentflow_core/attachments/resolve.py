"""
Resolve attachment file IDs to uploadable payloads (base64-encoded content).

Used by tools that need to send files to external services (email attachments,
Slack file uploads, etc.).
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
import mimetypes
from typing import TYPE_CHECKING, Any

from agentflow_core.attachment_metadata import metadata_conversation_id
from agentflow_core.attachment_policy import validate_attachment_file_id
from agentflow_core.attachments.ingestion import get_attachment_metadata
from agentflow_core.config.settings import DEFAULT_CONCURRENCY_LIMIT
from agentflow_core.context.tool_context import get_auth_principal, get_tenant_id, get_user_id
from agentflow_core.conversation_access import get_accessible_conversation_ids
from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.exceptions import ToolError
from agentflow_core.identity.authorization import principal_is_tenant_admin
from agentflow_core.storage.s3_service import get_s3_service
from agentflow_core.utils.async_tasks import bounded_gather

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _attachment_access_denied_error(file_id: str, *, tool_name: str) -> ToolError:
    return ToolError(
        f"Attachment access denied for UUID '{file_id}'.",
        tool_name=tool_name,
        error_type="ACCESS_DENIED",
        is_retryable=False,
    )


def _attachment_not_found_error(file_id: str, *, tool_name: str) -> ToolError:
    return ToolError(
        f"Attachment {file_id} not found.",
        tool_name=tool_name,
        error_type="NOT_FOUND",
        is_retryable=False,
    )


def has_attachment_admin_access() -> bool:
    """Share signed tenant-admin authority with API/Lab, inside the bound tenant only."""
    principal = get_auth_principal()
    tenant = get_tenant_id()
    return (
        tenant is not None
        and principal is not None
        and principal.tenant_name == tenant
        and principal_is_tenant_admin(principal)
    )


async def readable_attachment_ids(
    metadata_by_file_id: Mapping[str, Mapping[str, Any]], *, session: AsyncSession | None = None
) -> set[str]:
    """The attachments the request-scoped caller may read: one access query for the whole batch.

    A tenant admin reads every attachment. Anyone else reads an attachment linked to a conversation they can see,
    or an unlinked attachment they uploaded.
    """
    if has_attachment_admin_access():
        return set(metadata_by_file_id)
    user_id = get_user_id()
    if not user_id:
        return set()
    conversation_ids = {
        file_id: metadata_conversation_id(dict(metadata)) for file_id, metadata in metadata_by_file_id.items()
    }
    linked = sorted({conversation_id for conversation_id in conversation_ids.values() if conversation_id})
    accessible: set[str] = set()
    if linked:
        async with tenant_session_scope(session) as scoped:
            accessible = await get_accessible_conversation_ids(linked, user_id, session=scoped)
    return {
        file_id
        for file_id, conversation_id in conversation_ids.items()
        if (
            conversation_id in accessible
            if conversation_id
            else metadata_by_file_id[file_id].get("uploaded_by_user_id") == user_id
        )
    }


async def require_attachment_context_access(metadata: dict[str, Any], *, file_id: str, tool_name: str) -> None:
    """Authorize attachment use from request-scoped tool context."""
    if file_id not in await readable_attachment_ids({file_id: metadata}):
        raise _attachment_access_denied_error(file_id, tool_name=tool_name)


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
        try:
            valid_ids.append(validate_attachment_file_id(raw_file_id))
        except ValueError as exc:
            raise ToolError(str(exc), tool_name=tool_name) from exc

    async def _resolve_one(file_id: str) -> dict[str, str]:
        metadata = await get_attachment_metadata(file_id, tenant=tenant_id)
        if not metadata:
            raise _attachment_not_found_error(file_id, tool_name=tool_name)
        await require_attachment_context_access(metadata, file_id=file_id, tool_name=tool_name)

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

    # The first failure (by input order) is raised once the running fetches settle.
    return await bounded_gather(*(_resolve_one(fid) for fid in valid_ids), max_concurrent=DEFAULT_CONCURRENCY_LIMIT)
