"""Shared authorization helpers for uploaded attachments."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Security, status

from app.conversation_access import require_conversation_access
from app.endpoints.principal_guards import (
    MACHINE_CONVERSATIONS_SCOPE,
    is_tenant_admin_principal,
    require_user_principal,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.attachments import (
    collect_file_ids_from_artifact_content,
    get_attachment_metadata,
    validate_attachment_file_id,
)
from framework.attachments.ingestion import get_attachment_metadata_by_ids
from framework.attachments.metadata import attachment_belongs_to_conversation, metadata_conversation_id
from framework.database.base import conversation_part_attachment_reference_ids
from framework.database.connection import get_database, tenant_context
from framework.execution.attachments import gather_attachment_contents
from framework.services.access_control_service import get_accessible_conversation_ids
from framework.services.artifact_service import ArtifactService
from framework.services.conversation_service import ConversationService

_INACCESSIBLE_STATUS_CODES = frozenset(
    {
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
    }
)


async def get_attachment_read_principal(
    current_principal: AuthenticatedPrincipal = Security(get_current_principal, scopes=[MACHINE_CONVERSATIONS_SCOPE]),
) -> AuthenticatedPrincipal:
    """Admit users and scoped signed user delegation; never a bare service identity."""
    require_user_principal(current_principal, detail="Attachment reads require a user identity.")
    return current_principal


def _metadata_value(metadata: dict[str, Any], key: str) -> Any | None:
    value = metadata.get(key)
    if value is not None:
        return value
    nested = metadata.get("metadata")
    return nested.get(key) if isinstance(nested, dict) else None


def _metadata_matches_conversation(metadata: dict[str, Any], conversation_id: str) -> bool:
    nested = metadata.get("metadata")
    return attachment_belongs_to_conversation(
        conversation_id,
        row_conversation_id=metadata.get("conversation_id"),
        metadata_conversation_id=nested.get("conversation_id") if isinstance(nested, dict) else None,
    )


def attachment_uploader_id(metadata: dict[str, Any]) -> str | None:
    value = _metadata_value(metadata, "uploaded_by_user_id")
    return str(value) if value else None


def attachment_deletable_by(metadata: dict[str, Any], current_user: AuthenticatedPrincipal, *, is_admin: bool) -> bool:
    """Whether a caller who can read this attachment may delete it: its uploader or a tenant admin."""
    return is_admin or attachment_uploader_id(metadata) == current_user.user_id


def _require_unpadded_id(value: str, *, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{field_name} is required")
    stripped = value.strip()
    if value != stripped:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} cannot contain surrounding whitespace",
        )
    if field_name == "file_id":
        try:
            validate_attachment_file_id(value)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="file_id must be a canonical UUID",
            ) from exc
    return value


async def _require_attachment_metadata(file_id: str, tenant: str) -> dict[str, Any]:
    metadata = await get_attachment_metadata(file_id, tenant=tenant)
    if not metadata:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Attachment not found: {file_id}",
        )
    return metadata


async def require_attachment_access(metadata: dict[str, Any], current_user: AuthenticatedPrincipal) -> None:
    """Require caller access to an attachment.

    Attachments can be linked to conversations after upload, so the durable
    authorization sources are, in order:
    - tenant admin scope
    - conversation access for linked attachments
    - uploading user for pre-conversation/unassigned attachments
    """
    if await is_tenant_admin_principal(current_user, detail="Tenant admin required."):
        return

    normalized_conversation_id = metadata_conversation_id(metadata)
    if normalized_conversation_id:
        await require_conversation_access(normalized_conversation_id, current_user.user_id)
        return

    if attachment_uploader_id(metadata) == current_user.user_id:
        return

    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")


async def require_attachment_access_via_message_reference(
    *,
    file_id: str,
    message_id: str,
    current_user: AuthenticatedPrincipal,
) -> None:
    """Authorize a cross-conversation attachment through its destination message."""
    part = await ConversationService.get_conversation_part(message_id)
    if part is None or file_id not in conversation_part_attachment_reference_ids(part):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")

    try:
        await require_conversation_access(part.conversation_id, current_user.user_id)
    except HTTPException as exc:
        if exc.status_code in _INACCESSIBLE_STATUS_CODES:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found") from exc
        raise


async def get_authorized_attachment_metadata(
    file_id: str,
    current_user: AuthenticatedPrincipal,
    *,
    artifact_id: str | None = None,
    reference_message_id: str | None = None,
) -> dict[str, Any]:
    """Fetch attachment metadata and verify the caller can see it before content reads."""
    if artifact_id is not None:
        return await require_attachment_access_via_artifact(
            file_id=file_id, artifact_id=artifact_id, current_user=current_user
        )
    file_id = _require_unpadded_id(file_id, field_name="file_id")
    if reference_message_id is not None:
        reference_message_id = _require_unpadded_id(reference_message_id, field_name="message_id")
    metadata = await _require_attachment_metadata(file_id, current_user.tenant_name)
    try:
        await require_attachment_access(metadata, current_user)
    except HTTPException as exc:
        if reference_message_id is None or exc.status_code not in _INACCESSIBLE_STATUS_CODES:
            raise
        await require_attachment_access_via_message_reference(
            file_id=file_id,
            message_id=reference_message_id,
            current_user=current_user,
        )
    return metadata


async def get_deletable_attachment_metadata(file_id: str, current_user: AuthenticatedPrincipal) -> dict[str, Any]:
    """Fetch attachment metadata when the caller may delete the file: its uploader or a tenant admin.

    The caller must first be able to read the attachment. Every other reader, including conversation editors,
    gets the same 404 as a caller who cannot see the file.
    """
    metadata = await get_authorized_attachment_metadata(file_id, current_user)
    is_admin = await is_tenant_admin_principal(current_user, detail="Tenant admin required.")
    if attachment_deletable_by(metadata, current_user, is_admin=is_admin):
        return metadata
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")


async def gather_authorized_attachment_metadata_by_file_id(
    attachment_ids: list[str] | None,
    current_user: AuthenticatedPrincipal,
) -> dict[str, dict[str, Any]]:
    """Fetch authorized attachment metadata keyed by requested file ID."""
    if not attachment_ids:
        return {}

    file_ids = list(dict.fromkeys(_require_unpadded_id(value, field_name="file_id") for value in attachment_ids))
    is_admin = await is_tenant_admin_principal(current_user, detail="Tenant admin required.")
    async with tenant_context(current_user.tenant_name):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            metadata_by_id = await get_attachment_metadata_by_ids(file_ids, session=session)
            conversation_ids = list(
                dict.fromkeys(
                    conversation_id
                    for metadata in metadata_by_id.values()
                    if (conversation_id := metadata_conversation_id(metadata))
                )
            )
            accessible = (
                await get_accessible_conversation_ids(conversation_ids, current_user.user_id, session=session)
                if conversation_ids and not is_admin
                else set()
            )
    # Content I/O starts only after every requested file is authorized and the lease is returned.
    for file_id in file_ids:
        metadata = metadata_by_id.get(file_id)
        if metadata is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Attachment not found: {file_id}")
        if is_admin:
            continue
        conversation_id = metadata_conversation_id(metadata)
        if conversation_id:
            if conversation_id not in accessible:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
        elif attachment_uploader_id(metadata) != current_user.user_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")
    return {file_id: metadata_by_id[file_id] for file_id in file_ids}


async def require_attachment_access_via_artifact(
    *,
    file_id: str,
    artifact_id: str,
    current_user: AuthenticatedPrincipal,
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
    file_id = _require_unpadded_id(file_id, field_name="file_id")
    artifact_id = _require_unpadded_id(artifact_id, field_name="artifact_id")

    if await is_tenant_admin_principal(current_user, detail="Tenant admin required."):
        return await _require_attachment_metadata(file_id, current_user.tenant_name)

    artifact = await ArtifactService.get_artifact(artifact_id)
    if artifact is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    conversation_id = artifact.conversation_id
    if not isinstance(conversation_id, str) or not conversation_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    if conversation_id != conversation_id.strip():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    referenced_ids = collect_file_ids_from_artifact_content(artifact.content or {})
    if file_id not in referenced_ids:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    metadata = await _require_attachment_metadata(file_id, current_user.tenant_name)

    if not _metadata_matches_conversation(metadata, conversation_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    try:
        await require_conversation_access(conversation_id, current_user.user_id)
    except HTTPException as exc:
        if exc.status_code in _INACCESSIBLE_STATUS_CODES:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied") from exc
        raise

    return metadata


async def gather_authorized_attachment_contents(
    attachment_ids: list[str] | None,
    current_user: AuthenticatedPrincipal,
) -> list[dict[str, Any]]:
    """Fetch attachment contents after verifying each ID is visible to the caller."""

    try:
        metadata_by_file_id = await gather_authorized_attachment_metadata_by_file_id(attachment_ids, current_user)
        return await gather_attachment_contents(attachment_ids, authorized_metadata_by_file_id=metadata_by_file_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
