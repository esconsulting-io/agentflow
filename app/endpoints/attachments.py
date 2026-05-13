# pyright: reportArgumentType=false
"""
File Attachment Endpoints.

Handles file upload, processing, and management for agent conversations.
"""

import os
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, Query, UploadFile
from pydantic import BaseModel

from app.endpoints.attachment_access import (
    filter_authorized_attachments,
    get_authorized_attachment_metadata,
    require_attachment_access_via_artifact,
)
from app.endpoints.document_viewer import get_attachment_document_view
from app.endpoints.shared import MessageResponse, get_agent_by_id
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.artifacts.attachment_formats import ATTACHMENT_SOURCE_TAGS
from framework.attachments import delete_attachment, get_attachment_content, ingest_file, search_attachment_files
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import FileType
from framework.services.access_control_service import require_conversation_access

# Module-level singleton to avoid B008 linting error
_FILE_UPLOAD = File(..., description="File to upload")

logger = get_logger()

# Create router
# Router with authentication required for all routes
router = APIRouter(
    prefix="/agents",
    tags=["attachments"],
)


class AttachmentResponse(BaseModel):
    """Response model for file upload."""

    file_id: str
    original_name: str
    file_type: str
    file_size: int
    estimated_tokens: int
    summary: str
    uploaded_at: str


class AttachmentListResponse(BaseModel):
    """Response model for attachment search."""

    attachments: list[AttachmentResponse]
    total_count: int
    query_params: dict


def _require_conversation_id(value: str, field_name: str = "conversation_id") -> str:
    """Normalize and validate required conversation IDs."""
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail=f"{field_name} must be a string")
    normalized = value.strip()
    if not normalized:
        raise HTTPException(status_code=400, detail=f"{field_name} cannot be empty")
    return normalized


def _normalize_optional_conversation_id(value: str | None, field_name: str = "conversation_id") -> str | None:
    """Normalize optional conversation IDs, returning None for empty values."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail=f"{field_name} must be a string")
    normalized = value.strip()
    return normalized if normalized else None


def _require_attachment_filename(value: str | None) -> str:
    """Validate attachment filenames before using them in temp paths or storage keys."""
    filename = str(value or "").strip()
    if not filename:
        raise HTTPException(status_code=400, detail="File must have a name")
    if filename in {".", ".."} or any(ch in filename for ch in ("/", "\\")) or any(ord(ch) < 32 for ch in filename):
        raise HTTPException(status_code=400, detail="Filename contains invalid characters")
    return filename


def _to_attachment_response(att: dict) -> AttachmentResponse:
    """Build AttachmentResponse with explicit metadata invariants."""
    required_fields = [
        "file_id",
        "original_name",
        "file_type",
        "file_size",
        "estimated_tokens",
        "summary",
        "uploaded_at",
    ]
    missing = [field for field in required_fields if field not in att]
    if missing:
        raise ValueError(f"Attachment metadata missing required fields: {', '.join(missing)}")

    return AttachmentResponse(
        file_id=str(att["file_id"]),
        original_name=str(att["original_name"]),
        file_type=str(att["file_type"]),
        file_size=int(att["file_size"]),
        estimated_tokens=int(att["estimated_tokens"]),
        summary=str(att["summary"]),
        uploaded_at=str(att["uploaded_at"]),
    )


def _agent_metadata_id(agent, fallback_id: str) -> str:
    db_agent_id = getattr(agent, "_db_agent_id", None)
    if isinstance(db_agent_id, str) and db_agent_id.strip():
        return db_agent_id
    return fallback_id


async def _get_agent_metadata_id(agent_id: str) -> str:
    agent = await get_agent_by_id(agent_id)
    return _agent_metadata_id(agent, agent_id)


def _content_disposition(filename: str, *, disposition: str) -> str:
    safe_name = str(filename or "attachment").replace("\r", "").replace("\n", "")
    safe_name = safe_name.replace("/", "_").replace("\\", "_").strip() or "attachment"
    ascii_name = safe_name.encode("ascii", "ignore").decode("ascii").replace('"', "_") or "attachment"
    return f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(safe_name, safe='')}"


def _download_headers(filename: str, media_type: str | None) -> dict[str, str]:
    """Pick safe Content-Disposition + sniff-block for attachment downloads.

    HTML payloads force ``attachment`` to prevent the browser from rendering
    user-uploaded markup inline (XSS surface). ``X-Content-Type-Options:
    nosniff`` is set on every response so a wrong MIME never gets upgraded to
    HTML by the browser's content sniffer.
    """
    disposition = "attachment" if media_type and media_type.startswith("text/html") else "inline"
    return {
        "Content-Disposition": _content_disposition(filename, disposition=disposition),
        "Cache-Control": "public, max-age=3600",
        "X-Content-Type-Options": "nosniff",
    }


@router.post("/{id}/attachments", response_model=AttachmentResponse)
async def upload_attachment(
    current_user: Auth0User = Depends(get_current_user),
    id: str = Path(..., description="The agent ID"),
    conversation_id: str = Form(..., description="Conversation ID for the attachment"),
    file: UploadFile = _FILE_UPLOAD,
):
    """
    Upload and process file attachment for agent conversation.

    The file will be parsed and prepared for inclusion in chat context.
    Supported file types: .txt, .md, .pdf, .csv, .docx, .xlsx, .json, .html, .jpg, .png, .webp
    """

    conversation_id = _require_conversation_id(conversation_id)
    await require_conversation_access(conversation_id, current_user.auth0_user_id)

    agent = await get_agent_by_id(id)
    agent_metadata_id = _agent_metadata_id(agent, id)
    logger.debug(f"Upload for agent: {agent.name}")

    # Validate file type
    original_filename = _require_attachment_filename(file.filename)

    file_ext = os.path.splitext(original_filename)[1].lower()
    if not FileType.is_supported(file_ext):
        supported_types = ", ".join(FileType.get_supported_extensions())
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type: {file_ext}. Supported types: {supported_types}",
        )

    # Validate file size (check content-length if available)
    MAX_SIZE = 5 * 1024 * 1024  # 5MB
    if file.size and file.size > MAX_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"File too large: {file.size / 1024 / 1024:.1f}MB (max: 5MB)",
        )

    # Write to temp file for parsing, then upload to S3
    try:
        import tempfile
        import uuid

        content = await file.read()

        # Double-check file size
        if len(content) > MAX_SIZE:
            raise HTTPException(
                status_code=400,
                detail=f"File too large: {len(content) / 1024 / 1024:.1f}MB (max: 5MB)",
            )

        # Write to temp file for parsing
        unique_filename = f"{uuid.uuid4()}_{original_filename}"
        temp_dir = tempfile.mkdtemp(prefix="agentflow_upload_")
        file_path = os.path.join(temp_dir, unique_filename)

        with open(file_path, "wb") as buffer:
            buffer.write(content)

        logger.info(f"Saved uploaded file to temp: {file_path}")

        # Process file through ingestion system
        try:
            result = await ingest_file(
                file_path=file_path,
                original_filename=original_filename,
                agent_id=agent_metadata_id,
                conversation_id=conversation_id,
                tenant=current_user.tenant_name,  # Upload to tenant-scoped S3 bucket
                uploaded_by_user_id=current_user.auth0_user_id,
            )

            metadata = result["metadata"]

            # Return response
            return AttachmentResponse(
                file_id=metadata["file_id"],
                original_name=metadata["original_name"],
                file_type=metadata["file_type"],
                file_size=metadata["file_size"],
                estimated_tokens=metadata["estimated_tokens"],
                summary=metadata["summary"],
                uploaded_at=metadata["uploaded_at"],
            )

        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        finally:
            # Always clean up temp file/dir
            import shutil

            shutil.rmtree(temp_dir, ignore_errors=True)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error processing upload: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to upload file. Please try again.") from e


@router.get("/{id}/attachments", response_model=AttachmentListResponse)
async def list_attachments(
    current_user: Auth0User = Depends(get_current_user),
    id: str = Path(..., description="The agent ID"),
    conversation_id: str | None = None,
    file_type: str | None = None,
    query: str | None = None,
    limit: int = 20,
):
    """
    List attachments for an agent, optionally filtered by conversation, type, or name.
    """

    agent_metadata_id = await _get_agent_metadata_id(id)
    normalized_conversation_id = _normalize_optional_conversation_id(conversation_id)
    if normalized_conversation_id:
        await require_conversation_access(normalized_conversation_id, current_user.auth0_user_id)

    try:
        # Search attachments
        results = await search_attachment_files(
            query=query if query is not None else "",
            file_type=file_type if file_type is not None else "",
            conversation_id=normalized_conversation_id or "",
            agent_id=agent_metadata_id,
            limit=limit,
            tenant=current_user.tenant_name,
        )
        results = await filter_authorized_attachments(results, current_user)

        # Convert to response format
        attachments = [_to_attachment_response(att) for att in results]

        return AttachmentListResponse(
            attachments=attachments,
            total_count=len(attachments),
            query_params={
                "agent_id": id,
                "conversation_id": normalized_conversation_id,
                "file_type": file_type,
                "query": query,
                "limit": limit,
            },
        )

    except ValueError:
        logger.error("Attachment metadata contract violation in list_attachments", exc_info=True)
        raise HTTPException(status_code=500, detail="Invalid attachment metadata in storage") from None
    except Exception as e:
        logger.error(f"Error listing attachments: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list attachments") from e


@router.get("/{id}/attachments/{file_id}")
async def get_attachment_details(
    current_user: Auth0User = Depends(get_current_user),
    id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Get detailed information about a specific attachment."""

    agent_metadata_id = await _get_agent_metadata_id(id)

    try:
        metadata = await get_authorized_attachment_metadata(file_id, current_user)

        # Verify attachment belongs to this agent
        if metadata.get("agent_id") != agent_metadata_id:
            raise HTTPException(status_code=403, detail="Attachment belongs to different agent")

        file_content = await get_attachment_content(file_id, tenant=current_user.tenant_name)
        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")
        content = file_content["content"]

        return {
            "metadata": {
                "file_id": metadata["file_id"],
                "original_name": metadata["original_name"],
                "file_type": metadata["file_type"],
                "file_size": metadata["file_size"],
                "conversation_id": metadata["conversation_id"],
                "uploaded_at": metadata["uploaded_at"],
                "estimated_tokens": metadata["estimated_tokens"],
            },
            "content": {
                "summary": content["summary"],
                "text_preview": (content["text"][:500] + "..." if len(content["text"]) > 500 else content["text"]),
                "structured": content.get("structured"),
                "full_text_length": len(content["text"]),
            },
        }

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error getting attachment details: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get attachment details") from e


@router.delete("/{id}/attachments/{file_id}", response_model=MessageResponse)
async def delete_attachment_endpoint(
    current_user: Auth0User = Depends(get_current_user),
    id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Delete an attachment."""

    agent_metadata_id = await _get_agent_metadata_id(id)

    try:
        metadata = await get_authorized_attachment_metadata(file_id, current_user)

        # Verify attachment belongs to this agent
        if metadata.get("agent_id") != agent_metadata_id:
            raise HTTPException(status_code=403, detail="Attachment belongs to different agent")

        # Delete the attachment
        success = await delete_attachment(file_id, tenant=current_user.tenant_name)

        if not success:
            raise HTTPException(status_code=500, detail="Failed to delete attachment")

        logger.info(f"Deleted attachment {file_id} for agent {agent_metadata_id}")

        return MessageResponse(message=f"Attachment {file_id} deleted successfully")

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error deleting attachment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete attachment") from e


@router.get("/{id}/attachments/{file_id}/content")
async def get_attachment_content_endpoint(
    current_user: Auth0User = Depends(get_current_user),
    id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Get full text content of an attachment for preview."""
    return await get_attachment_document_view(current_user=current_user, file_id=file_id, agent_id=id)


@router.get("/{id}/attachments/{file_id}/download")
async def download_attachment(
    current_user: Auth0User = Depends(get_current_user),
    id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Download the original attachment file."""

    agent_metadata_id = await _get_agent_metadata_id(id)

    try:
        metadata = await get_authorized_attachment_metadata(file_id, current_user)

        # Verify attachment belongs to this agent
        if metadata.get("agent_id") != agent_metadata_id:
            raise HTTPException(status_code=403, detail="Attachment belongs to different agent")

        # Get file from S3 (no local fallback)
        s3_key = metadata.get("s3_key")
        if not s3_key:
            raise HTTPException(status_code=404, detail=f"Attachment {file_id} has no S3 key")

        from framework.services.s3_service import get_s3_service

        s3_service = get_s3_service(current_user.tenant_name)

        # Get file content directly from S3
        file_content = await s3_service.download_file(s3_key, return_content=True)

        # Determine appropriate media type for inline rendering
        import mimetypes

        mime, _ = mimetypes.guess_type(metadata["original_name"])
        media_type = mime or "application/octet-stream"

        from fastapi.responses import Response

        logger.info(f"Serving download for attachment {file_id} from S3: {s3_key}")

        response = Response(
            content=file_content,
            media_type=media_type,
            headers=_download_headers(metadata["original_name"], media_type),
        )
        return response

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error downloading attachment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to download attachment") from e


# Universal router with authentication required for all routes
universal_router = APIRouter(
    prefix="/attachments",
    tags=["universal-attachments"],
)


# Recognized provenance tags for ``source``. Anything else is rejected up-front
# so attribution stays meaningful for downstream cleanup tooling. The
# save_as_file tool tags are auto-generated from
# ``framework.artifacts.attachment_formats`` so adding a new
# ``(artifact_type, fmt)`` pair lights up here without a hand edit.
# ``chart_png`` is the one upload-only tag — browser-rendered chart screenshots
# bypass vision-LLM parsing and never originate from save_as_file.
_ALLOWED_UPLOAD_SOURCES = ATTACHMENT_SOURCE_TAGS | frozenset({"chart_png"})


# Universal attachment upload (no agent requirement)
@universal_router.post("", response_model=AttachmentResponse)
async def upload_universal_attachment(
    current_user: Auth0User = Depends(get_current_user),
    conversation_id: str | None = Form(None, description="Conversation ID for the attachment"),
    source: str | None = Form(
        None,
        description=(
            "Optional provenance tag persisted in attachment metadata. Recognized values: "
            "'chart_png' (browser-rendered chart screenshots — skips vision-LLM parsing); "
            f"{', '.join(repr(tag) for tag in sorted(ATTACHMENT_SOURCE_TAGS))} "
            "(set by the save_as_file tool)."
        ),
    ),
    file: UploadFile = _FILE_UPLOAD,
):
    """
    Upload and process file attachment universally (not tied to specific agent).

    The file will be parsed and prepared for inclusion in chat context.
    Supported file types: .txt, .md, .pdf, .csv, .docx, .xlsx, .json, .html, .jpg, .png, .webp
    """
    conversation_id = _normalize_optional_conversation_id(conversation_id)

    # ``source`` arrives as ``None`` from real HTTP requests when the form field
    # is omitted, but as a ``Form()`` ``FieldInfo`` sentinel when this function
    # is called directly (unit tests bypass the FastAPI dependency machinery).
    # Treat any non-string as "not provided" so direct callers don't have to
    # thread a placeholder through.
    normalized_source: str | None = None
    if isinstance(source, str):
        normalized_source = source.strip()
        if not normalized_source:
            normalized_source = None
        elif normalized_source not in _ALLOWED_UPLOAD_SOURCES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported source: {normalized_source}. Allowed: {sorted(_ALLOWED_UPLOAD_SOURCES)}",
            )

    if conversation_id:
        try:
            await require_conversation_access(conversation_id, current_user.auth0_user_id)
        except HTTPException as exc:
            if exc.status_code == 404:
                raise HTTPException(status_code=400, detail=f"conversation_id not found: {conversation_id}") from exc
            raise

    # Validate file type
    original_filename = _require_attachment_filename(file.filename)

    file_ext = os.path.splitext(original_filename)[1].lower()
    if not FileType.is_supported(file_ext):
        supported_types = ", ".join(FileType.get_supported_extensions())
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type: {file_ext}. Supported types: {supported_types}",
        )

    if normalized_source == "chart_png" and file_ext != ".png":
        raise HTTPException(
            status_code=400,
            detail=f"source=chart_png requires a .png upload, got {file_ext}",
        )

    # Validate file size (check content-length if available)
    MAX_SIZE = 5 * 1024 * 1024  # 5MB
    if file.size and file.size > MAX_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"File too large: {file.size / 1024 / 1024:.1f}MB (max: 5MB)",
        )

    try:
        import tempfile
        import uuid

        content = await file.read()

        # Double-check file size
        if len(content) > MAX_SIZE:
            raise HTTPException(
                status_code=400,
                detail=f"File too large: {len(content) / 1024 / 1024:.1f}MB (max: 5MB)",
            )

        # Write to temp file for parsing
        unique_filename = f"{uuid.uuid4()}_{original_filename}"
        temp_dir = tempfile.mkdtemp(prefix="agentflow_upload_")
        file_path = os.path.join(temp_dir, unique_filename)

        with open(file_path, "wb") as buffer:
            buffer.write(content)

        logger.info(f"Saved universal uploaded file to temp: {file_path}")

        # Process file through ingestion system with universal agent_id
        try:
            result = await ingest_file(
                file_path=file_path,
                original_filename=original_filename,
                agent_id="universal",  # Use universal agent_id
                conversation_id=conversation_id,
                tenant=current_user.tenant_name,  # Upload to tenant-scoped S3 bucket
                uploaded_by_user_id=current_user.auth0_user_id,
                source=normalized_source,
            )

            metadata = result["metadata"]

            # Return response
            return AttachmentResponse(
                file_id=metadata["file_id"],
                original_name=metadata["original_name"],
                file_type=metadata["file_type"],
                file_size=metadata["file_size"],
                estimated_tokens=metadata["estimated_tokens"],
                summary=metadata["summary"],
                uploaded_at=metadata["uploaded_at"],
            )

        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        finally:
            # Always clean up temp file/dir
            import shutil

            shutil.rmtree(temp_dir, ignore_errors=True)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error processing universal upload: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to upload file. Please try again.") from e


# Universal attachment listing (no agent requirement)
@universal_router.get("", response_model=AttachmentListResponse)
async def list_universal_attachments(
    current_user: Auth0User = Depends(get_current_user),  # Required for tenant context
    conversation_id: str | None = None,
    file_type: str | None = None,
    query: str | None = None,
    limit: int = 20,
):
    """
    List all attachments universally, optionally filtered by conversation, type, or name.
    """
    normalized_conversation_id = _normalize_optional_conversation_id(conversation_id)
    if normalized_conversation_id:
        await require_conversation_access(normalized_conversation_id, current_user.auth0_user_id)

    try:
        # Search attachments without agent_id filter
        results = await search_attachment_files(
            query=query if query is not None else "",
            file_type=file_type if file_type is not None else "",
            conversation_id=normalized_conversation_id or "",
            agent_id="",  # Empty agent_id means search all
            limit=limit,
            tenant=current_user.tenant_name,
        )
        results = await filter_authorized_attachments(results, current_user)

        # Convert to response format
        attachments = [_to_attachment_response(att) for att in results]

        return AttachmentListResponse(
            attachments=attachments,
            total_count=len(attachments),
            query_params={
                "agent_id": "universal",
                "conversation_id": normalized_conversation_id,
                "file_type": file_type,
                "query": query,
                "limit": limit,
            },
        )

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error listing universal attachments: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list attachments") from e


# Universal attachment details (no agent requirement)
@universal_router.get("/{file_id}")
async def get_universal_attachment_details(
    current_user: Auth0User = Depends(get_current_user),  # Required for tenant context
    file_id: str = Path(..., description="The file ID"),
):
    """Get detailed information about a specific attachment."""

    try:
        metadata = await get_authorized_attachment_metadata(file_id, current_user)
        file_content = await get_attachment_content(file_id, tenant=current_user.tenant_name)
        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")
        content = file_content["content"]

        return {
            "metadata": {
                "file_id": metadata["file_id"],
                "original_name": metadata["original_name"],
                "file_type": metadata["file_type"],
                "file_size": metadata["file_size"],
                "conversation_id": metadata["conversation_id"],
                "uploaded_at": metadata["uploaded_at"],
                "estimated_tokens": metadata["estimated_tokens"],
            },
            "content": {
                "summary": content["summary"],
                "text_preview": (content["text"][:500] + "..." if len(content["text"]) > 500 else content["text"]),
                "structured": content.get("structured"),
                "full_text_length": len(content["text"]),
            },
        }

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error getting universal attachment details: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get attachment details") from e


# Universal attachment content (no agent requirement)
@universal_router.get("/{file_id}/content")
async def get_universal_attachment_content(
    current_user: Auth0User = Depends(get_current_user),  # Required for tenant context
    file_id: str = Path(..., description="The file ID"),
):
    """Get full text content of an attachment for preview."""
    return await get_attachment_document_view(current_user=current_user, file_id=file_id)


# Universal attachment deletion (no agent requirement)
@universal_router.delete("/{file_id}", response_model=MessageResponse)
async def delete_universal_attachment(
    current_user: Auth0User = Depends(get_current_user),  # Required for tenant context
    file_id: str = Path(..., description="The file ID"),
):
    """Delete an attachment."""

    try:
        await get_authorized_attachment_metadata(file_id, current_user)

        # Delete the attachment (universal - no agent validation)
        success = await delete_attachment(file_id, tenant=current_user.tenant_name)

        if not success:
            raise HTTPException(status_code=500, detail="Failed to delete attachment")

        logger.info(f"Deleted universal attachment {file_id}")

        return MessageResponse(message=f"Attachment {file_id} deleted successfully")

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error deleting universal attachment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete attachment") from e


# Universal attachment download (no agent requirement)
@universal_router.get("/{file_id}/download")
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
    current_user: Auth0User = Depends(get_current_user),
):
    """Download the original attachment file."""

    try:
        artifact_id_value = artifact_id.strip() if isinstance(artifact_id, str) else None
        if artifact_id_value:
            metadata = await require_attachment_access_via_artifact(
                file_id=file_id,
                artifact_id=artifact_id_value,
                current_user=current_user,
            )
        else:
            metadata = await get_authorized_attachment_metadata(file_id, current_user)

        # Get file from S3 (no local fallback)
        s3_key = metadata.get("s3_key")
        if not s3_key:
            raise HTTPException(status_code=404, detail=f"Attachment {file_id} has no S3 key")

        from framework.services.s3_service import get_s3_service

        s3_service = get_s3_service(current_user.tenant_name)

        # Get file content directly from S3
        file_content = await s3_service.download_file(s3_key, return_content=True)

        # Determine appropriate media type for inline rendering
        import mimetypes

        mime, _ = mimetypes.guess_type(metadata["original_name"])
        media_type = mime or "application/octet-stream"

        from fastapi.responses import Response

        logger.info(f"Serving universal download for attachment {file_id} from S3: {s3_key}")

        response = Response(
            content=file_content,
            media_type=media_type,
            headers=_download_headers(metadata["original_name"], media_type),
        )
        return response

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error downloading universal attachment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to download attachment") from e
