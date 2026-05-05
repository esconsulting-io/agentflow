"""Shared authorization helpers for uploaded attachments."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, status

from app.endpoints.principal_guards import is_tenant_admin_principal
from app.middleware.auth0_middleware import Auth0User
from framework.attachments import get_attachment_metadata
from framework.execution.attachments import gather_attachment_contents
from framework.services.access_control_service import require_conversation_access


def _metadata_value(metadata: dict[str, Any], key: str) -> Any | None:
    value = metadata.get(key)
    if value is not None:
        return value
    nested = metadata.get("metadata")
    return nested.get(key) if isinstance(nested, dict) else None


def attachment_uploader_id(metadata: dict[str, Any]) -> str | None:
    value = _metadata_value(metadata, "uploaded_by_user_id")
    return str(value) if value else None


async def require_attachment_access(metadata: dict[str, Any], current_user: Auth0User) -> None:
    """Require caller access to an attachment.

    Attachments can be linked to conversations after upload, so the durable
    authorization sources are, in order:
    - tenant admin scope
    - conversation access for linked attachments
    - uploading user for pre-conversation/unassigned attachments
    """
    if await is_tenant_admin_principal(current_user, detail="Tenant admin required."):
        return

    conversation_id = _metadata_value(metadata, "conversation_id")
    normalized_conversation_id = str(conversation_id).strip() if conversation_id else ""
    if normalized_conversation_id:
        await require_conversation_access(normalized_conversation_id, current_user.auth0_user_id)
        return

    if attachment_uploader_id(metadata) == current_user.auth0_user_id:
        return

    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")


async def get_authorized_attachment_metadata(file_id: str, current_user: Auth0User) -> dict[str, Any]:
    """Fetch attachment metadata and verify the caller can see it before content reads."""
    metadata = await get_attachment_metadata(file_id, tenant=current_user.tenant_name)
    if not metadata:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Attachment not found: {file_id}")
    await require_attachment_access(metadata, current_user)
    return metadata


async def gather_authorized_attachment_contents(
    attachment_ids: list[str] | None,
    current_user: Auth0User,
) -> list[dict[str, Any]]:
    """Fetch attachment contents after verifying each ID is visible to the caller."""

    async def _authorize_attachment(file_id: str) -> None:
        await get_authorized_attachment_metadata(file_id, current_user)

    try:
        return await gather_attachment_contents(attachment_ids, authorize_file_id=_authorize_attachment)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


async def filter_authorized_attachments(
    attachments: list[dict[str, Any]],
    current_user: Auth0User,
) -> list[dict[str, Any]]:
    """Filter attachment metadata to rows visible to the caller."""
    if await is_tenant_admin_principal(current_user, detail="Tenant admin required."):
        return attachments

    visible: list[dict[str, Any]] = []
    for attachment in attachments:
        try:
            await require_attachment_access(attachment, current_user)
        except HTTPException as exc:
            if exc.status_code in {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND}:
                continue
            raise
        visible.append(attachment)
    return visible
