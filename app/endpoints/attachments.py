"""
File Attachment Endpoints.

Handles file upload, processing, and management for agent conversations.
"""

import os

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, UploadFile
from pydantic import BaseModel

from app.endpoints.shared import get_agent_by_id
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.attachments import (
    delete_attachment,
    get_attachment_content,
    get_attachment_metadata,
    ingest_file,
    search_attachment_files,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import FileType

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


class AttachmentUpdateRequest(BaseModel):
    """Request model for updating attachment metadata."""

    conversation_id: str | None = None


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


@router.post("/{agent_id}/attachments", response_model=AttachmentResponse)
async def upload_attachment(
    current_user: Auth0User = Depends(get_current_user),
    agent_id: str = Path(..., description="The agent ID"),
    conversation_id: str = Form(..., description="Conversation ID for the attachment"),
    file: UploadFile = _FILE_UPLOAD,
):
    """
    Upload and process file attachment for agent conversation.

    The file will be parsed and prepared for inclusion in chat context.
    Supported file types: .txt, .pdf, .csv, .docx, .xlsx, .json, .jpg, .png, .webp
    """

    conversation_id = _require_conversation_id(conversation_id)

    # Validate agent exists
    try:
        agent = await get_agent_by_id(agent_id)
        logger.debug(f"Upload for agent: {agent.name}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}") from e

    # Validate file type
    if not file.filename:
        raise HTTPException(status_code=400, detail="File must have a name")

    file_ext = os.path.splitext(file.filename)[1].lower()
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
        unique_filename = f"{uuid.uuid4()}_{file.filename}"
        temp_dir = tempfile.mkdtemp(prefix="agentflow_upload_")
        file_path = os.path.join(temp_dir, unique_filename)

        with open(file_path, "wb") as buffer:
            buffer.write(content)

        logger.info(f"Saved uploaded file to temp: {file_path}")

        # Process file through ingestion system
        try:
            result = await ingest_file(
                file_path=file_path,
                original_filename=file.filename,
                agent_id=agent_id,
                conversation_id=conversation_id,
                tenant=current_user.tenant_name,  # Upload to tenant-scoped S3 bucket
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

    except Exception as e:
        logger.error(f"Error processing upload: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, 
            detail="Failed to upload file. Please try again."
        ) from e


@router.get("/{agent_id}/attachments", response_model=AttachmentListResponse)
async def list_attachments(
    current_user: Auth0User = Depends(get_current_user),
    agent_id: str = Path(..., description="The agent ID"),
    conversation_id: str | None = None,
    file_type: str | None = None,
    query: str | None = None,
    limit: int = 20,
):
    """
    List attachments for an agent, optionally filtered by conversation, type, or name.
    """

    # Validate agent exists
    try:
        await get_agent_by_id(agent_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}") from e

    try:
        # Search attachments
        results = await search_attachment_files(
            query=query if query is not None else "",
            file_type=file_type if file_type is not None else "",
            conversation_id=conversation_id if conversation_id is not None else "",
            agent_id=agent_id,
            limit=limit,
            tenant=current_user.tenant_name,
        )

        # Convert to response format
        attachments = [_to_attachment_response(att) for att in results]

        return AttachmentListResponse(
            attachments=attachments,
            total_count=len(attachments),
            query_params={
                "agent_id": agent_id,
                "conversation_id": conversation_id,
                "file_type": file_type,
                "query": query,
                "limit": limit,
            },
        )

    except ValueError:
        logger.error("Attachment metadata contract violation in list_attachments", exc_info=True)
        raise HTTPException(status_code=500, detail="Invalid attachment metadata in storage")
    except Exception as e:
        logger.error(f"Error listing attachments: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list attachments") from e


@router.get("/{agent_id}/attachments/{file_id}")
async def get_attachment_details(
    current_user: Auth0User = Depends(get_current_user),
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Get detailed information about a specific attachment."""

    # Validate agent exists
    try:
        await get_agent_by_id(agent_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}") from e

    try:
        # Get attachment content
        file_content = await get_attachment_content(file_id, tenant=current_user.tenant_name)

        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")

        metadata = file_content["metadata"]
        content = file_content["content"]

        # Verify attachment belongs to this agent
        if metadata["agent_id"] != agent_id:
            raise HTTPException(status_code=403, detail="Attachment belongs to different agent")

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


@router.put("/{agent_id}/attachments/{file_id}")
async def update_attachment_metadata_endpoint(
    request: AttachmentUpdateRequest,
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Update metadata for a specific attachment.
    
    DEPRECATED: This endpoint is not implemented. Attachment metadata
    (conversation_id) is set at upload time and should not be changed.
    """
    raise HTTPException(
        status_code=501,
        detail="Attachment metadata updates are not supported. Metadata is set at upload time."
    )


@router.delete("/{agent_id}/attachments/{file_id}")
async def delete_attachment_endpoint(
    current_user: Auth0User = Depends(get_current_user),
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Delete an attachment."""

    # Validate agent exists
    try:
        await get_agent_by_id(agent_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}") from e

    try:
        # Get attachment metadata to verify ownership
        file_content = await get_attachment_content(file_id, tenant=current_user.tenant_name)

        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")

        metadata = file_content["metadata"]

        # Verify attachment belongs to this agent
        if metadata["agent_id"] != agent_id:
            raise HTTPException(status_code=403, detail="Attachment belongs to different agent")

        # Delete the attachment
        success = await delete_attachment(file_id, tenant=current_user.tenant_name)

        if not success:
            raise HTTPException(status_code=500, detail="Failed to delete attachment")

        logger.info(f"Deleted attachment {file_id} for agent {agent_id}")

        return {"message": f"Attachment {file_id} deleted successfully"}

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error deleting attachment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete attachment") from e


@router.get("/{agent_id}/attachments/{file_id}/content")
async def get_attachment_content_endpoint(
    current_user: Auth0User = Depends(get_current_user),
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Get full text content of an attachment for preview."""

    # Validate agent exists
    try:
        await get_agent_by_id(agent_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}") from e

    try:
        # Get attachment content
        file_content = await get_attachment_content(file_id, tenant=current_user.tenant_name)

        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")

        metadata = file_content["metadata"]
        content = file_content["content"]

        # Verify attachment belongs to this agent
        if metadata["agent_id"] != agent_id:
            raise HTTPException(status_code=403, detail="Attachment belongs to different agent")

        # Return full content in DocumentViewerModal format
        return {
            "filename": metadata["original_name"],
            "file_path": f"attachment/{file_id}",
            "content": content["text"],  # Full text content
            "size": metadata["file_size"],
            "last_modified": metadata["uploaded_at"],
            "file_type": metadata["file_type"].replace(".", ""),  # Remove dot for consistency
            "encoding": "utf-8",
            "summary": content["summary"],
        }

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error getting attachment content: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get attachment content") from e


@router.get("/{agent_id}/attachments/{file_id}/download")
async def download_attachment(
    current_user: Auth0User = Depends(get_current_user),
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Download the original attachment file."""
    from fastapi.responses import FileResponse

    # Validate agent exists
    try:
        await get_agent_by_id(agent_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}") from e

    try:
        # Get attachment metadata WITHOUT re-parsing content
        file_content = await get_attachment_metadata(file_id, tenant=current_user.tenant_name)

        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")

        metadata = file_content

        # Verify attachment belongs to this agent
        if metadata["agent_id"] != agent_id:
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

        # Create response with file content and proper headers
        response = Response(
            content=file_content,
            media_type=media_type,
            headers={
                "Content-Disposition": f"inline; filename=\"{metadata['original_name']}\"",
                "Cache-Control": "public, max-age=3600",  # Cache for 1 hour
            },
        )
        return response

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error downloading attachment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to download attachment") from e


# Universal router with authentication required for all routes
universal_router = APIRouter(
    prefix="/api/attachments",
    tags=["universal-attachments"],
)


# Universal attachment upload (no agent requirement)
@universal_router.post("", response_model=AttachmentResponse)
async def upload_universal_attachment(
    current_user: Auth0User = Depends(get_current_user),
    conversation_id: str | None = Form(None, description="Conversation ID for the attachment"),
    file: UploadFile = _FILE_UPLOAD,
):
    """
    Upload and process file attachment universally (not tied to specific agent).

    The file will be parsed and prepared for inclusion in chat context.
    Supported file types: .txt, .pdf, .csv, .docx, .xlsx, .json, .jpg, .png, .webp
    """
    conversation_id = _normalize_optional_conversation_id(conversation_id)

    if conversation_id:
        from framework.database.connection import get_database, set_current_tenant

        set_current_tenant(current_user.tenant_name)
        db = await get_database()
        conversation_exists = await db.verify_conversation_access(conversation_id)
        if not conversation_exists:
            raise HTTPException(status_code=400, detail=f"conversation_id not found: {conversation_id}")

    # Validate file type
    if not file.filename:
        raise HTTPException(status_code=400, detail="File must have a name")

    file_ext = os.path.splitext(file.filename)[1].lower()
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
        unique_filename = f"{uuid.uuid4()}_{file.filename}"
        temp_dir = tempfile.mkdtemp(prefix="agentflow_upload_")
        file_path = os.path.join(temp_dir, unique_filename)

        with open(file_path, "wb") as buffer:
            buffer.write(content)

        logger.info(f"Saved universal uploaded file to temp: {file_path}")

        # Process file through ingestion system with universal agent_id
        try:
            result = await ingest_file(
                file_path=file_path,
                original_filename=file.filename,
                agent_id="universal",  # Use universal agent_id
                conversation_id=conversation_id,
                tenant=current_user.tenant_name,  # Upload to tenant-scoped S3 bucket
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

    except Exception as e:
        logger.error(f"Error processing universal upload: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, 
            detail="Failed to upload file. Please try again."
        ) from e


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

    try:
        # Search attachments without agent_id filter
        results = await search_attachment_files(
            query=query if query is not None else "",
            file_type=file_type if file_type is not None else "",
            conversation_id=conversation_id if conversation_id is not None else "",
            agent_id="",  # Empty agent_id means search all
            limit=limit,
            tenant=current_user.tenant_name,
        )

        # Convert to response format
        attachments = [
            _to_attachment_response(att)
            for att in results
        ]

        return AttachmentListResponse(
            attachments=attachments,
            total_count=len(attachments),
            query_params={
                "agent_id": "universal",
                "conversation_id": conversation_id,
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
        # Get attachment content (universal - no agent validation)
        file_content = await get_attachment_content(file_id, tenant=current_user.tenant_name)

        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")

        metadata = file_content["metadata"]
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

    try:
        # Get attachment content (universal - no agent validation)
        file_content = await get_attachment_content(file_id, tenant=current_user.tenant_name)

        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")

        metadata = file_content["metadata"]
        content = file_content["content"]

        # Return full content in DocumentViewerModal format
        return {
            "filename": metadata["original_name"],
            "file_path": f"attachment/{file_id}",
            "content": content["text"],  # Full text content
            "size": metadata["file_size"],
            "last_modified": metadata["uploaded_at"],
            "file_type": metadata["file_type"].replace(".", ""),  # Remove dot for consistency
            "encoding": "utf-8",
            "summary": content["summary"],
        }

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error getting universal attachment content: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get attachment content") from e


# Universal attachment deletion (no agent requirement)
@universal_router.delete("/{file_id}")
async def delete_universal_attachment(
    current_user: Auth0User = Depends(get_current_user),  # Required for tenant context
    file_id: str = Path(..., description="The file ID"),
):
    """Delete an attachment."""

    try:
        # Get attachment metadata first to verify it exists
        file_content = await get_attachment_content(file_id, tenant=current_user.tenant_name)

        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")

        # Delete the attachment (universal - no agent validation)
        success = await delete_attachment(file_id, tenant=current_user.tenant_name)

        if not success:
            raise HTTPException(status_code=500, detail="Failed to delete attachment")

        logger.info(f"Deleted universal attachment {file_id}")

        return {"message": f"Attachment {file_id} deleted successfully"}

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error deleting universal attachment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete attachment") from e


# Universal attachment download (no agent requirement)
@universal_router.get("/{file_id}/download")
async def download_universal_attachment(
    file_id: str = Path(..., description="The file ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Download the original attachment file."""
    from fastapi.responses import FileResponse

    try:
        # Get attachment metadata WITHOUT re-parsing content
        file_content = await get_attachment_metadata(file_id, tenant=current_user.tenant_name)

        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")

        metadata = file_content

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

        # Create response with file content and proper headers
        response = Response(
            content=file_content,
            media_type=media_type,
            headers={
                "Content-Disposition": f"inline; filename=\"{metadata['original_name']}\"",
                "Cache-Control": "public, max-age=3600",  # Cache for 1 hour
            },
        )
        return response

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Error downloading universal attachment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to download attachment") from e
