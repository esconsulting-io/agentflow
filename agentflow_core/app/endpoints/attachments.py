# pyright: reportArgumentType=false
"""
File Attachment Endpoints.

Handles file upload, processing, and management for agent conversations.
"""

import asyncio
from datetime import datetime
import mimetypes
import os
import shutil
import tempfile
from typing import Annotated, Any, Literal, overload

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, Query, UploadFile
from fastapi.params import Form as FormParam
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict

from agentflow_core.app.agent_catalog import get_active_agent_catalog_entry
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.conversation_access import require_attachment_upload_access, require_conversation_access
from agentflow_core.app.endpoints.attachment_access import (
    attachment_deletable_by,
    get_attachment_read_principal,
    get_authorized_attachment_metadata,
    get_deletable_attachment_metadata,
    require_attachment_access_via_artifact,
)
from agentflow_core.app.endpoints.document_viewer import DocumentViewerResponse, get_attachment_document_view
from agentflow_core.app.endpoints.download_headers import download_headers, download_responses
from agentflow_core.app.endpoints.execution_principal import bind_selected_scope_partition
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_offset
from agentflow_core.app.endpoints.principal_guards import is_tenant_admin_principal
from agentflow_core.app.endpoints.shared import MessageResponse, get_agent_by_id, require_conversation_agent_scope
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.artifacts.attachment_formats import attachment_source_tags
from agentflow_core.attachments import (
    MAX_ATTACHMENT_FILE_SIZE_BYTES,
    AttachmentProcessingStatus,
    attachment_policy_payload,
    build_attachment_excerpt,
    count_attachment_files,
    delete_attachment,
    get_attachment_content,
    ingest_file,
    search_attachment_files,
)
from agentflow_core.attachments.ingestion import attachment_temp_path
from agentflow_core.config.settings import settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.attachment_store import AttachmentStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.authorization import principal_is_chat_only
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.image_formats import VISION_FILE_TYPES
from agentflow_core.listing_cursor import decode_timestamp_cursor, encode_timestamp_cursor, listing_context
from agentflow_core.models.enums import FileType
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.storage.s3_service import get_s3_service

# Module-level singleton to avoid B008 linting error
_FILE_UPLOAD = File(..., description="File to upload")
MAX_UPLOAD_SIZE = MAX_ATTACHMENT_FILE_SIZE_BYTES

logger = get_logger()

# Create router
# Router with authentication required for all routes
router = APIRouter(
    prefix="/agents",
    tags=["attachments"],
    dependencies=[Depends(bind_selected_scope_partition)],
)


class AttachmentMetadata(BaseModel):
    file_id: str
    original_name: str
    file_type: str
    file_size: int
    estimated_tokens: int
    uploaded_at: str
    processing_status: AttachmentProcessingStatus = "ready"
    processing_error_code: str | None = None
    processing_error: str | None = None
    content_preview_truncated: bool = False


class AttachmentResponse(AttachmentMetadata):
    """Response model for file upload."""

    summary: str
    can_delete: bool


class AttachmentDetailMetadata(AttachmentMetadata):
    conversation_id: str | None


class AttachmentContentPreview(BaseModel):
    summary: str
    text_preview: str
    structured: dict[str, Any] | None
    full_text_length: int


class AttachmentDetails(BaseModel):
    metadata: AttachmentDetailMetadata
    content: AttachmentContentPreview


class AttachmentFileMetadataResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: str
    original_name: str
    file_type: str
    file_size: int
    content_type: str | None


def _attachment_file_metadata_response(metadata: dict[str, Any]) -> AttachmentFileMetadataResponse:
    return AttachmentFileMetadataResponse(
        file_id=metadata["file_id"],
        original_name=metadata["original_name"],
        file_type=metadata["file_type"],
        file_size=metadata["file_size"],
        content_type=metadata.get("content_type"),
    )


def _attachment_response(metadata: dict[str, Any], *, can_delete: bool) -> AttachmentResponse:
    return AttachmentResponse(
        file_id=metadata["file_id"],
        original_name=metadata["original_name"],
        file_type=metadata["file_type"],
        file_size=metadata["file_size"],
        estimated_tokens=metadata["estimated_tokens"],
        summary=metadata["summary"],
        uploaded_at=metadata["uploaded_at"],
        processing_status=metadata.get("processing_status", "ready"),
        processing_error_code=metadata.get("processing_error_code"),
        processing_error=metadata.get("processing_error"),
        content_preview_truncated=metadata.get("content_preview_truncated", False),
        can_delete=can_delete,
    )


def _attachment_list_items(
    results: list[dict[str, Any]], current_user: AuthenticatedPrincipal, *, is_admin: bool
) -> list[AttachmentResponse]:
    return [
        AttachmentResponse.model_validate(
            {**att, "can_delete": attachment_deletable_by(att, current_user, is_admin=is_admin)}
        )
        for att in results
    ]


class AttachmentPolicyResponse(BaseModel):
    """Public attachment limits used by upload and chat clients."""

    max_file_size_bytes: int
    max_file_count: int
    max_context_tokens_per_file: int


class AttachmentListResponse(BaseModel):
    """Response model for attachment search."""

    attachments: list[AttachmentResponse]
    total_count: int
    query_params: dict
    next_cursor: str | None = None


class AttachmentExcerptResponse(BaseModel):
    """Bounded attachment text for transient citation previews."""

    filename: str
    file_type: str
    size: int
    excerpt: str
    truncated: bool


@overload
def _validate_conversation_id(value: str | None, *, required: Literal[True]) -> str: ...


@overload
def _validate_conversation_id(value: str | None, *, required: Literal[False]) -> str | None: ...


def _validate_conversation_id(value: str | None, *, required: bool) -> str | None:
    """Exact validation for ``conversation_id`` Form/Query params."""
    if value is None:
        if required:
            raise ApiError(400, ErrorCode.ATTACHMENT_CONVERSATION_REQUIRED, "conversation_id is required")
        return None
    if not isinstance(value, str):
        raise ApiError(400, ErrorCode.ATTACHMENT_CONVERSATION_INVALID, "conversation_id must be a string")
    if value == "":
        if required:
            raise ApiError(400, ErrorCode.ATTACHMENT_CONVERSATION_INVALID, "conversation_id cannot be empty")
        return None
    stripped = value.strip()
    if value != stripped:
        if not stripped:
            raise ApiError(400, ErrorCode.ATTACHMENT_CONVERSATION_INVALID, "conversation_id cannot be empty")
        raise ApiError(
            400,
            ErrorCode.ATTACHMENT_CONVERSATION_INVALID,
            "conversation_id cannot include leading or trailing whitespace",
        )
    return value


def _validate_upload_source(source: object) -> str | None:
    if source is None or source == "" or isinstance(source, FormParam):
        return None
    if not isinstance(source, str):
        raise ApiError(400, ErrorCode.ATTACHMENT_SOURCE_INVALID, "source must be a string")
    if source != source.strip():
        raise ApiError(400, ErrorCode.ATTACHMENT_SOURCE_INVALID, "source cannot include leading or trailing whitespace")
    allowed_sources = _allowed_upload_sources()
    if source not in allowed_sources:
        raise ApiError(
            400,
            ErrorCode.ATTACHMENT_SOURCE_INVALID,
            f"Unsupported source: {source}. Allowed: {sorted(allowed_sources)}",
        )
    return source


def _validate_size_category(value: str | None) -> str | None:
    if value is None:
        return None
    if value not in {"small", "medium", "large"}:
        raise ApiError(400, ErrorCode.ATTACHMENT_SIZE_INVALID, "size_category must be one of: small, medium, large")
    return value


def _safe_attachment_filename(value: str | None) -> str:
    """Validate attachment filenames before using them in temp paths or storage keys."""
    filename = str(value or "").strip()
    if not filename:
        raise ApiError(400, ErrorCode.ATTACHMENT_NAME_REQUIRED, "File must have a name")
    if filename in {".", ".."} or any(ch in filename for ch in ("/", "\\")) or any(ord(ch) < 32 for ch in filename):
        raise ApiError(400, ErrorCode.ATTACHMENT_NAME_INVALID, "Filename contains invalid characters")
    return filename


def _agent_metadata_id(agent, fallback_id: str) -> str:
    db_agent_id = getattr(agent, "_db_agent_id", None)
    if isinstance(db_agent_id, str) and db_agent_id.strip():
        return db_agent_id
    return fallback_id


async def _get_agent_metadata_id(agent_id: str, *, session: DbSession | None = None) -> str:
    agent = await get_active_agent_catalog_entry(agent_id, session=session)
    return _agent_metadata_id(agent, agent_id)


def _upload_size_error(file_size: int, max_bytes: int) -> HTTPException:
    return ApiError(
        400,
        ErrorCode.ATTACHMENT_TOO_LARGE,
        f"File too large: {file_size / 1024 / 1024:.1f}MB (max: {max_bytes / 1024 / 1024:.4g}MB)",
    )


async def _admit_upload(principal: AuthenticatedPrincipal) -> int:
    """Return the caller's upload byte limit, refusing a chat-only member who already stores the allowed number."""
    if not principal_is_chat_only(principal):
        return MAX_UPLOAD_SIZE
    # Concurrent uploads can pass together and overshoot by that many files.
    stored = await AttachmentStore(await get_database()).count_uploaded_by(principal.user_id)
    if stored >= settings.AGENTFLOW_CHAT_ONLY_MAX_UPLOADS:
        raise ApiError(
            403,
            ErrorCode.ATTACHMENT_STORAGE_LIMIT_REACHED,
            f"This account has reached its limit of {settings.AGENTFLOW_CHAT_ONLY_MAX_UPLOADS} stored attachments.",
        )
    return min(MAX_UPLOAD_SIZE, settings.AGENTFLOW_CHAT_ONLY_MAX_UPLOAD_BYTES)


async def _write_upload_to_temp(
    file: UploadFile, original_filename: str, *, max_bytes: int = MAX_UPLOAD_SIZE
) -> tuple[str, str]:
    """Stream an upload to a temporary file while enforcing the byte limit."""
    if file.size is not None and file.size > max_bytes:
        raise _upload_size_error(file.size, max_bytes)

    temp_dir = tempfile.mkdtemp(prefix="agentflow_upload_")
    bytes_written = 0
    try:
        file_path = str(attachment_temp_path(temp_dir, original_filename))
        buffer = await asyncio.to_thread(open, file_path, "wb")
        with buffer:
            while chunk := await file.read(1024 * 1024):
                bytes_written += len(chunk)
                if bytes_written > max_bytes:
                    raise _upload_size_error(bytes_written, max_bytes)
                await asyncio.to_thread(buffer.write, chunk)
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return temp_dir, file_path


@router.post("/{agent_id}/attachments", response_model=AttachmentResponse, dependencies=[authorize(RESOURCE_ACCESS)])
async def upload_attachment(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    id: str = Path(..., alias="agent_id", description="The agent id"),
    conversation_id: str = Form(..., description="Conversation ID for the attachment"),
    file: UploadFile = _FILE_UPLOAD,
):
    """
    Upload and process file attachment for agent conversation.

    The file will be parsed and prepared for inclusion in chat context.
    Supports the document, image, audio, video, and WebVTT extensions declared by FileType.
    """

    conversation_id = _validate_conversation_id(conversation_id, required=True)
    await require_attachment_upload_access(conversation_id, current_user.user_id)

    agent = await get_agent_by_id(id)
    agent_metadata_id = _agent_metadata_id(agent, id)
    conversation = await ConversationService.get_conversation(conversation_id)
    if conversation is None:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"conversation_id not found: {conversation_id}")
    require_conversation_agent_scope(conversation, agent_metadata_id)
    logger.debug(f"Upload for agent: {agent.name}")

    # Validate file type
    original_filename = _safe_attachment_filename(file.filename)

    file_ext = os.path.splitext(original_filename)[1].lower()
    if not FileType.is_supported(file_ext):
        supported_types = ", ".join(FileType.get_supported_extensions())
        raise ApiError(
            400,
            ErrorCode.ATTACHMENT_TYPE_UNSUPPORTED,
            f"Unsupported file type: {file_ext}. Supported types: {supported_types}",
        )

    # Stream to temp for parsing, then upload to S3.
    max_bytes = await _admit_upload(current_user)
    temp_dir, file_path = await _write_upload_to_temp(file, original_filename, max_bytes=max_bytes)

    logger.info(f"Saved uploaded file to temp: {file_path}")

    # Process file through ingestion system
    try:
        result = await ingest_file(
            file_path=file_path,
            original_filename=original_filename,
            agent_id=agent_metadata_id,
            conversation_id=conversation_id,
            tenant=current_user.tenant_name,  # Upload to tenant-scoped S3 bucket
            uploaded_by_user_id=current_user.user_id,
        )

        metadata = result["metadata"]

        # Return response
        return _attachment_response(
            metadata,
            can_delete=attachment_deletable_by(
                metadata,
                current_user,
                is_admin=await is_tenant_admin_principal(current_user, detail="Tenant admin required."),
            ),
        )

    except ValueError as e:
        raise ApiError(400, ErrorCode.ATTACHMENT_UPLOAD_INVALID, str(e)) from e

    finally:
        # Always clean up temp file/dir
        shutil.rmtree(temp_dir, ignore_errors=True)


def _attachment_list_context(principal: AuthenticatedPrincipal, *filters: object) -> str:
    """Bind an attachment-list cursor to the caller and every filter, so it cannot continue another listing."""
    return listing_context(
        listing="attachments", tenant=principal.tenant_name, caller=principal.user_id, filters=list(filters)
    )


def _decode_attachment_cursor(cursor: str | None, context: str) -> tuple[datetime, str] | None:
    if cursor is None:
        return None
    try:
        return decode_timestamp_cursor(cursor, context=context, field="uploaded_at")
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, "Invalid or mismatched attachment cursor.") from exc


def _attachment_page(
    results: list[dict[str, Any]], limit: int, context: str
) -> tuple[list[dict[str, Any]], str | None]:
    """Split a ``limit + 1`` newest-first read into the page and the cursor after its last row."""
    if len(results) <= limit:
        return results, None
    anchor = results[limit - 1]
    at = datetime.fromisoformat(anchor["uploaded_at"])
    return results[:limit], encode_timestamp_cursor(at, anchor["file_id"], context=context, field="uploaded_at")


@router.get("/{agent_id}/attachments", response_model=AttachmentListResponse)
async def list_attachments(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    id: str = Path(..., alias="agent_id", description="The agent id"),
    conversation_id: str | None = None,
    file_type: str | None = None,
    file_types: list[str] | None = Query(None),
    query: str | None = None,
    size_category: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(None, min_length=1, max_length=2048, description="next_cursor of the previous page"),
):
    """
    List attachments for an agent, optionally filtered by conversation, type, or name.
    """

    viewer_user_id = (
        None if await is_tenant_admin_principal(current_user, detail="Tenant admin required.") else current_user.user_id
    )

    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            agent_metadata_id = await _get_agent_metadata_id(id, session=session)
            # Query validation stays behind the agent lookup: an unknown agent
            # answers 404 before a malformed parameter answers 400.
            conversation_id = _validate_conversation_id(conversation_id, required=False)
            size_category = _validate_size_category(size_category)
            if conversation_id:
                await require_conversation_access(conversation_id, current_user.user_id, session=session)
            context = _attachment_list_context(
                current_user, id, conversation_id, file_type, file_types, query, size_category, viewer_user_id
            )
            # Search attachments
            results = await search_attachment_files(
                query=query if query is not None else "",
                file_type=file_type if file_type is not None else "",
                file_types=file_types,
                size_category=size_category,
                conversation_id=conversation_id or "",
                agent_id=agent_metadata_id,
                limit=limit + 1,
                after=_decode_attachment_cursor(cursor, context),
                legacy_offset=legacy_offset(offset, cursor),
                viewer_user_id=viewer_user_id,
                tenant=current_user.tenant_name,
                session=session,
            )
            total_count = await count_attachment_files(
                query=query if query is not None else "",
                file_type=file_type if file_type is not None else "",
                file_types=file_types,
                size_category=size_category,
                conversation_id=conversation_id or "",
                agent_id=agent_metadata_id,
                viewer_user_id=viewer_user_id,
                tenant=current_user.tenant_name,
                session=session,
            )

        results, next_cursor = _attachment_page(results, limit, context)
        # Convert to response format
        attachments = _attachment_list_items(results, current_user, is_admin=viewer_user_id is None)
    except ValueError:
        logger.error(
            "Attachment metadata contract violation in list_attachments",
            event="attachment.list.metadata_invalid",
            exc_info=True,
        )
        raise ApiError(500, ErrorCode.ATTACHMENT_METADATA_INVALID, "Invalid attachment metadata in storage") from None

    return AttachmentListResponse(
        attachments=attachments,
        total_count=total_count,
        query_params={
            "agent_id": id,
            "conversation_id": conversation_id,
            "file_type": file_type,
            "file_types": file_types,
            "query": query,
            "size_category": size_category,
            "limit": limit,
            "offset": offset,
            "cursor": cursor,
        },
        next_cursor=next_cursor,
    )


async def _attachment_details(file_id: str, tenant: str, metadata: dict[str, Any]) -> AttachmentDetails:
    file_content = await get_attachment_content(
        file_id,
        tenant=tenant,
        metadata=metadata,
    )
    if not file_content:
        raise ApiError(404, ErrorCode.ATTACHMENT_NOT_FOUND, f"Attachment not found: {file_id}")
    content = file_content["content"]
    text = content["text"]
    return AttachmentDetails(
        metadata=AttachmentDetailMetadata.model_validate(file_content["metadata"]),
        content=AttachmentContentPreview(
            summary=content["summary"],
            text_preview=text[:500] + "..." if len(text) > 500 else text,
            structured=content.get("structured"),
            full_text_length=len(text),
        ),
    )


@router.get("/{agent_id}/attachments/{file_id}", response_model=AttachmentDetails)
async def get_attachment_details(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    id: str = Path(..., alias="agent_id", description="The agent id"),
    file_id: str = Path(..., description="The file ID"),
):
    """Get detailed information about a specific attachment."""

    agent_metadata_id = await _get_agent_metadata_id(id)

    metadata = await get_authorized_attachment_metadata(file_id, current_user)

    # Verify attachment belongs to this agent
    if metadata.get("agent_id") != agent_metadata_id:
        raise ApiError(403, ErrorCode.ATTACHMENT_AGENT_MISMATCH, "Attachment belongs to different agent")

    return await _attachment_details(file_id, current_user.tenant_name, metadata)


@router.delete(
    "/{agent_id}/attachments/{file_id}", response_model=MessageResponse, dependencies=[authorize(RESOURCE_ACCESS)]
)
async def delete_attachment_endpoint(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    id: str = Path(..., alias="agent_id", description="The agent id"),
    file_id: str = Path(..., description="The file ID"),
):
    """Delete an attachment. Only its uploader or a tenant admin may delete it."""

    agent_metadata_id = await _get_agent_metadata_id(id)

    metadata = await get_deletable_attachment_metadata(file_id, current_user)

    # Verify attachment belongs to this agent
    if metadata.get("agent_id") != agent_metadata_id:
        raise ApiError(403, ErrorCode.ATTACHMENT_AGENT_MISMATCH, "Attachment belongs to different agent")

    # Delete the attachment
    success = await delete_attachment(file_id, tenant=current_user.tenant_name)

    if not success:
        raise ApiError(500, ErrorCode.ATTACHMENT_DELETE_FAILED, "Failed to delete attachment")

    logger.info(f"Deleted attachment {file_id} for agent {agent_metadata_id}")

    return MessageResponse(message=f"Attachment {file_id} deleted successfully")


@router.get("/{agent_id}/attachments/{file_id}/content", response_model=DocumentViewerResponse)
async def get_attachment_content_endpoint(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    id: str = Path(..., alias="agent_id", description="The agent id"),
    file_id: str = Path(..., description="The file ID"),
):
    """Get full text content of an attachment for preview."""
    return await get_attachment_document_view(current_user=current_user, file_id=file_id, agent_id=id)


@router.get("/{agent_id}/attachments/{file_id}/download", response_class=Response, responses=download_responses("*/*"))
async def download_attachment(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    id: str = Path(..., alias="agent_id", description="The agent id"),
    file_id: str = Path(..., description="The file ID"),
):
    """Download the original attachment file."""

    agent_metadata_id = await _get_agent_metadata_id(id)

    metadata = await get_authorized_attachment_metadata(file_id, current_user)

    # Verify attachment belongs to this agent
    if metadata.get("agent_id") != agent_metadata_id:
        raise ApiError(403, ErrorCode.ATTACHMENT_AGENT_MISMATCH, "Attachment belongs to different agent")

    return await _attachment_download_response(file_id, metadata, current_user.tenant_name)


async def _attachment_download_response(file_id: str, metadata: dict, tenant_name: str) -> Response:
    """Serve bytes after route authorization completes."""
    # Get file from S3 (no local fallback)
    s3_key = metadata.get("s3_key")
    if not s3_key:
        raise ApiError(404, ErrorCode.ATTACHMENT_KEY_MISSING, f"Attachment {file_id} has no S3 key")

    s3_service = get_s3_service(tenant_name)

    # Get file content directly from S3
    file_content = await s3_service.download_file(s3_key, return_content=True)

    # Determine appropriate media type for inline rendering

    mime, _ = mimetypes.guess_type(metadata["original_name"])
    media_type = mime or "application/octet-stream"

    logger.debug("Serving attachment download", data={"file_id": file_id})

    return Response(
        content=file_content,
        media_type=media_type,
        headers=download_headers(metadata["original_name"], media_type),
    )


# Universal router with authentication required for all routes
universal_router = APIRouter(
    prefix="/attachments",
    tags=["universal-attachments"],
    dependencies=[Depends(bind_selected_scope_partition)],
)
AttachmentMessageId = Annotated[
    str | None,
    Query(description="Optional destination message that references this attachment"),
]


# Recognized provenance tags for ``source``. Anything else is rejected up-front
# so attribution stays meaningful for downstream cleanup tooling. The
# save_as_file tool tags are auto-generated from
# ``framework.artifacts.attachment_formats`` so adding a new
# ``(artifact_type, fmt)`` pair lights up here without a hand edit.
# Browser exports and inspection images are upload-only provenance tags.
# Both bypass vision-caption parsing and never originate from save_as_file.
def _allowed_upload_sources() -> frozenset[str]:
    return attachment_source_tags() | frozenset({"chart_png", "artifact_image"})


# Universal attachment upload (no agent requirement)
@universal_router.post("", response_model=AttachmentResponse, dependencies=[authorize(RESOURCE_ACCESS)])
async def upload_universal_attachment(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    conversation_id: str | None = Form(None, description="Conversation ID for the attachment"),
    source: str | None = Form(
        None,
        description=(
            "Optional provenance tag persisted in attachment metadata. Recognized values: "
            "'chart_png' (chart export) or 'artifact_image' (visual inspection) skip vision-LLM parsing; "
            "artifact export tags set by the save_as_file tool."
        ),
    ),
    file: UploadFile = _FILE_UPLOAD,
):
    """
    Upload and process file attachment universally (not tied to specific agent).

    The file will be parsed and prepared for inclusion in chat context.
    Supports the document, image, audio, video, and WebVTT extensions declared by FileType.
    """
    conversation_id = _validate_conversation_id(conversation_id, required=False)

    # ``source`` arrives as ``None`` from real HTTP requests when the form field
    # is omitted, but as a ``Form()`` ``FieldInfo`` sentinel when this function
    # is called directly (unit tests bypass the FastAPI dependency machinery).
    # Treat only that sentinel as "not provided" so direct callers don't have to
    # thread a placeholder through while malformed values still fail closed.
    normalized_source = _validate_upload_source(source)

    if conversation_id:
        try:
            await require_attachment_upload_access(conversation_id, current_user.user_id)
        except HTTPException as exc:
            if exc.status_code == 404:
                raise ApiError(
                    400, ErrorCode.CONVERSATION_NOT_FOUND, f"conversation_id not found: {conversation_id}"
                ) from exc
            raise

    # Validate file type
    original_filename = _safe_attachment_filename(file.filename)

    file_ext = os.path.splitext(original_filename)[1].lower()
    if not FileType.is_supported(file_ext):
        supported_types = ", ".join(FileType.get_supported_extensions())
        raise ApiError(
            400,
            ErrorCode.ATTACHMENT_TYPE_UNSUPPORTED,
            f"Unsupported file type: {file_ext}. Supported types: {supported_types}",
        )

    if normalized_source == "chart_png" and file_ext != ".png":
        raise ApiError(400, ErrorCode.CHART_PNG_REQUIRED, f"source=chart_png requires a .png upload, got {file_ext}")

    if normalized_source == "artifact_image" and file_ext not in VISION_FILE_TYPES:
        raise ApiError(400, ErrorCode.ARTIFACT_IMAGE_UNSUPPORTED, "artifact_image requires a PNG, JPEG or WebP image.")

    # Stream to temp for parsing, then upload to S3.
    max_bytes = await _admit_upload(current_user)
    temp_dir, file_path = await _write_upload_to_temp(file, original_filename, max_bytes=max_bytes)

    logger.info(f"Saved universal uploaded file to temp: {file_path}")

    # Process file through ingestion system with universal agent_id
    try:
        if normalized_source == "artifact_image" and await asyncio.to_thread(os.path.getsize, file_path) > 5_000_000:
            raise ApiError(413, ErrorCode.REQUEST_TOO_LARGE, "Inspection images must not exceed 5 MB.")
        result = await ingest_file(
            file_path=file_path,
            original_filename=original_filename,
            agent_id="universal",  # Use universal agent_id
            conversation_id=conversation_id,
            tenant=current_user.tenant_name,  # Upload to tenant-scoped S3 bucket
            uploaded_by_user_id=current_user.user_id,
            source=normalized_source,
        )

        metadata = result["metadata"]

        # Return response
        return _attachment_response(
            metadata,
            can_delete=attachment_deletable_by(
                metadata,
                current_user,
                is_admin=await is_tenant_admin_principal(current_user, detail="Tenant admin required."),
            ),
        )

    except ValueError as e:
        raise ApiError(400, ErrorCode.ATTACHMENT_UPLOAD_INVALID, str(e)) from e

    finally:
        # Always clean up temp file/dir
        shutil.rmtree(temp_dir, ignore_errors=True)


@universal_router.get("/policy", response_model=AttachmentPolicyResponse)
async def get_universal_attachment_policy(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Return the attachment limits shared by the uploader and chat request."""
    policy = attachment_policy_payload()
    if principal_is_chat_only(current_user):
        policy["max_file_size_bytes"] = min(MAX_UPLOAD_SIZE, settings.AGENTFLOW_CHAT_ONLY_MAX_UPLOAD_BYTES)
    return policy


# Universal attachment listing (no agent requirement)
@universal_router.get("", response_model=AttachmentListResponse)
async def list_universal_attachments(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),  # Required for tenant context
    conversation_id: str | None = None,
    file_type: str | None = None,
    file_types: list[str] | None = Query(None),
    query: str | None = None,
    size_category: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(None, min_length=1, max_length=2048, description="next_cursor of the previous page"),
):
    """
    List all attachments universally, optionally filtered by conversation, type, or name.
    """
    conversation_id = _validate_conversation_id(conversation_id, required=False)
    size_category = _validate_size_category(size_category)
    viewer_user_id = (
        None if await is_tenant_admin_principal(current_user, detail="Tenant admin required.") else current_user.user_id
    )

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        if conversation_id:
            await require_conversation_access(conversation_id, current_user.user_id, session=session)
        context = _attachment_list_context(
            current_user, None, conversation_id, file_type, file_types, query, size_category, viewer_user_id
        )
        # Search attachments without agent_id filter
        results = await search_attachment_files(
            query=query if query is not None else "",
            file_type=file_type if file_type is not None else "",
            file_types=file_types,
            size_category=size_category,
            conversation_id=conversation_id or "",
            agent_id="",  # Empty agent_id means search all
            limit=limit + 1,
            after=_decode_attachment_cursor(cursor, context),
            legacy_offset=legacy_offset(offset, cursor),
            viewer_user_id=viewer_user_id,
            tenant=current_user.tenant_name,
            session=session,
        )
        total_count = await count_attachment_files(
            query=query if query is not None else "",
            file_type=file_type if file_type is not None else "",
            file_types=file_types,
            size_category=size_category,
            conversation_id=conversation_id or "",
            viewer_user_id=viewer_user_id,
            tenant=current_user.tenant_name,
            session=session,
        )

    results, next_cursor = _attachment_page(results, limit, context)
    # Convert to response format
    attachments = _attachment_list_items(results, current_user, is_admin=viewer_user_id is None)

    return AttachmentListResponse(
        attachments=attachments,
        total_count=total_count,
        query_params={
            "agent_id": "universal",
            "conversation_id": conversation_id,
            "file_type": file_type,
            "file_types": file_types,
            "query": query,
            "size_category": size_category,
            "limit": limit,
            "offset": offset,
            "cursor": cursor,
        },
        next_cursor=next_cursor,
    )


# Universal attachment details (no agent requirement)
@universal_router.get("/{file_id}/metadata", response_model=AttachmentFileMetadataResponse)
async def get_universal_attachment_file_metadata(
    file_id: Annotated[str, Path(description="The attachment file ID")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_attachment_read_principal)],
    artifact_id: Annotated[str | None, Query(description="Owning artifact context for attachment access")] = None,
) -> AttachmentFileMetadataResponse:
    """Read display metadata without loading or parsing stored file content."""
    metadata = await get_authorized_attachment_metadata(file_id, current_user, artifact_id=artifact_id)
    return _attachment_file_metadata_response(metadata)


@universal_router.get("/{file_id}", response_model=AttachmentDetails)
async def get_universal_attachment_details(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),  # Required for tenant context
    file_id: str = Path(..., description="The file ID"),
):
    """Get detailed information about a specific attachment."""

    metadata = await get_authorized_attachment_metadata(file_id, current_user)
    return await _attachment_details(file_id, current_user.tenant_name, metadata)


# Universal attachment content (no agent requirement)
@universal_router.get("/{file_id}/content", response_model=DocumentViewerResponse)
async def get_universal_attachment_content(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),  # Required for tenant context
    file_id: str = Path(..., description="The file ID"),
    artifact_id: Annotated[str | None, Query(description="Owning artifact context for attachment access")] = None,
    message_id: AttachmentMessageId = None,
):
    """Get full text content of an attachment for preview."""
    if message_id is None:
        return await get_attachment_document_view(current_user=current_user, file_id=file_id, artifact_id=artifact_id)
    return await get_attachment_document_view(
        current_user=current_user,
        file_id=file_id,
        artifact_id=artifact_id,
        reference_message_id=message_id,
    )


@universal_router.get("/{file_id}/excerpt", response_model=AttachmentExcerptResponse)
async def get_universal_attachment_excerpt(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    file_id: str = Path(..., description="The file ID"),
):
    """Get a bounded text excerpt for a transient attachment citation preview."""
    metadata = await get_authorized_attachment_metadata(file_id, current_user)
    excerpt, overflow_truncated = build_attachment_excerpt(metadata.get("text_excerpt") or "")

    return AttachmentExcerptResponse(
        filename=metadata["original_name"],
        file_type=metadata["file_type"].replace(".", ""),
        size=metadata["file_size"],
        excerpt=excerpt,
        truncated=bool(metadata.get("text_excerpt_truncated")) or overflow_truncated,
    )


# Universal attachment deletion (no agent requirement)
@universal_router.delete("/{file_id}", response_model=MessageResponse, dependencies=[authorize(RESOURCE_ACCESS)])
async def delete_universal_attachment(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),  # Required for tenant context
    file_id: str = Path(..., description="The file ID"),
):
    """Delete an attachment. Only its uploader or a tenant admin may delete it."""

    await get_deletable_attachment_metadata(file_id, current_user)

    # Delete the attachment (universal - no agent validation)
    success = await delete_attachment(file_id, tenant=current_user.tenant_name)

    if not success:
        raise ApiError(500, ErrorCode.ATTACHMENT_DELETE_FAILED, "Failed to delete attachment")

    logger.info(f"Deleted universal attachment {file_id}")

    return MessageResponse(message=f"Attachment {file_id} deleted successfully")


# Universal attachment download (no agent requirement)
@universal_router.get("/{file_id}/download", response_class=Response, responses=download_responses("*/*"))
async def download_universal_attachment(
    file_id: str = Path(..., description="The file ID"),
    artifact_id: str | None = Query(
        None,
        description=(
            "Optional owning artifact id. When provided, authorization runs against "
            "the artifact's conversation_id instead of the attachment's, surviving "
            "the ondelete=SET NULL orphan-attachment race for replayed conversations."
        ),
    ),
    message_id: AttachmentMessageId = None,
    current_user: AuthenticatedPrincipal = Depends(get_attachment_read_principal),
):
    """Download the original attachment file."""

    artifact_id_value = artifact_id if isinstance(artifact_id, str) else None
    if artifact_id_value:
        metadata = await require_attachment_access_via_artifact(
            file_id=file_id,
            artifact_id=artifact_id_value,
            current_user=current_user,
        )
    elif message_id is None:
        metadata = await get_authorized_attachment_metadata(file_id, current_user)
    else:
        metadata = await get_authorized_attachment_metadata(
            file_id,
            current_user,
            reference_message_id=message_id,
        )

    return await _attachment_download_response(file_id, metadata, current_user.tenant_name)
