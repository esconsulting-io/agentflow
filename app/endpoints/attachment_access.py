"""Shared authorization helpers for uploaded attachments."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, status

from app.endpoints.principal_guards import is_tenant_admin_principal
from app.middleware.auth0_middleware import Auth0User
from framework.attachments import collect_file_ids_from_artifact_content, get_attachment_metadata
from framework.execution.attachments import gather_attachment_contents
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_service import ArtifactService


def _metadata_value(metadata: dict[str, Any], key: str) -> Any | None:
    value = metadata.get(key)
    if value is not None:
        return value
    nested = metadata.get("metadata")
    return nested.get(key) if isinstance(nested, dict) else None


def _conversation_id_candidates(metadata: dict[str, Any]) -> set[str]:
    candidates: set[str] = set()
    nested = metadata.get("metadata")
    if isinstance(nested, dict):
        nested_conversation_id = nested.get("conversation_id")
        if nested_conversation_id:
            candidates.add(str(nested_conversation_id).strip())

    row_conversation_id = metadata.get("conversation_id")
    if row_conversation_id:
        candidates.add(str(row_conversation_id).strip())

    candidates.discard("")
    return candidates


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

    conversation_id = metadata.get("conversation_id")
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


async def require_attachment_access_via_artifact(
    *,
    file_id: str,
    artifact_id: str,
    current_user: Auth0User,
) -> dict[str, Any]:
    """Authorize an attachment download via its owning artifact.

    Required because ``attachments.conversation_id`` is ``ondelete=SET NULL`` —
    DB-layer conversation resets/replays orphan attachments, breaking the
    primary auth path. The artifact_instance row carries the canonical
    conversation link and survives.

    Security: verifies the ``file_id`` belongs to the artifact's conversation
    before trusting editable artifact content, then verifies the file is
    actually referenced inside that content.

    Raises ``HTTPException(403)`` on any failure — including artifact missing,
    ``file_id`` not associated with artifact, or conversation access denied.
    Returns the attachment metadata dict on success.
    """
    if await is_tenant_admin_principal(current_user, detail="Tenant admin required."):
        metadata = await get_attachment_metadata(file_id, tenant=current_user.tenant_name)
        if not metadata:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Attachment not found: {file_id}",
            )
        return metadata

    artifact = await ArtifactService.get_artifact(artifact_id)
    if artifact is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    conversation_id = str(artifact.conversation_id or "").strip()
    if not conversation_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    referenced_ids = collect_file_ids_from_artifact_content(artifact.content or {})
    if file_id not in referenced_ids:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    metadata = await get_attachment_metadata(file_id, tenant=current_user.tenant_name)
    if not metadata:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Attachment not found: {file_id}",
        )

    if conversation_id not in _conversation_id_candidates(metadata):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    try:
        await require_conversation_access(conversation_id, current_user.auth0_user_id)
    except HTTPException as exc:
        if exc.status_code in {
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_404_NOT_FOUND,
        }:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied") from exc
        raise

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
