"""
File Attachment Endpoints.

Handles file upload, processing, and management for agent conversations.
"""

import os

from fastapi import APIRouter, File, Form, HTTPException, Path, UploadFile
from pydantic import BaseModel

from framework.attachments import (
    delete_attachment,
    get_attachment_content,
    ingest_file,
    search_attachment_files,
    update_attachment_metadata,
)
from framework.attachments.ingestion import get_attachment_metadata
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import FileType
from framework.services import ServiceRegistry

from app.endpoints.shared import get_agent_by_id

logger = get_logger()

# Create router
router = APIRouter(prefix="/agents", tags=["attachments"])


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


@router.post("/{agent_id}/attachments", response_model=AttachmentResponse)
async def upload_attachment(
    agent_id: str = Path(..., description="The agent ID"),
    conversation_id: str = Form(..., description="Conversation ID for the attachment"),
    file: UploadFile = File(..., description="File to upload"),
):
    """
    Upload and process file attachment for agent conversation.

    The file will be parsed and prepared for inclusion in chat context.
    Supported file types: .txt, .pdf, .csv, .docx, .xlsx, .json, .jpg, .png, .webp
    """

    # Validate agent exists
    try:
        agent = get_agent_by_id(agent_id)
        logger.debug(f"Upload for agent: {agent.name}")
    except Exception:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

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

    # Create temp file for processing
    temp_file = None
    try:
        # Create uploads directory structure
        upload_dir = f"uploads/attachments/{agent_id}_{conversation_id}"
        os.makedirs(upload_dir, exist_ok=True)

        # Save uploaded file with unique name
        import uuid

        unique_filename = f"{uuid.uuid4()}_{file.filename}"
        file_path = os.path.join(upload_dir, unique_filename)

        # Write file content
        with open(file_path, "wb") as buffer:
            content = await file.read()

            # Double-check file size
            if len(content) > MAX_SIZE:
                raise HTTPException(
                    status_code=400,
                    detail=f"File too large: {len(content) / 1024 / 1024:.1f}MB (max: 5MB)",
                )

            buffer.write(content)

        logger.info(f"Saved uploaded file: {file_path}")

        # Process file through ingestion system
        try:
            result = await ingest_file(
                file_path=file_path,
                original_filename=file.filename,
                agent_id=agent_id,
                conversation_id=conversation_id,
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
            # Clean up file on processing error
            if os.path.exists(file_path):
                os.remove(file_path)
            raise HTTPException(status_code=400, detail=str(e))

    except HTTPException:
        # Re-raise HTTP exceptions
        raise
    except Exception as e:
        # Clean up on unexpected error
        logger.error(f"Error processing upload: {e}")
        raise HTTPException(status_code=500, detail=f"Error processing file: {str(e)}")


@router.get("/{agent_id}/attachments", response_model=AttachmentListResponse)
async def list_attachments(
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
        agent = get_agent_by_id(agent_id)
    except Exception:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    try:
        # Search attachments
        results = search_attachment_files(
            query=query if query is not None else "",
            file_type=file_type if file_type is not None else "",
            conversation_id=conversation_id if conversation_id is not None else "",
            agent_id=agent_id,
            limit=limit,
        )

        # Convert to response format
        attachments = [
            AttachmentResponse(
                file_id=str(att.get("file_id") or ""),
                original_name=str(att.get("original_name") or ""),
                file_type=str(att.get("file_type") or ""),
                file_size=int(att.get("file_size") or 0),
                estimated_tokens=int(att.get("estimated_tokens") or 0),
                summary=str(att.get("summary") or ""),
                uploaded_at=str(att.get("uploaded_at") or ""),
            )
            for att in results
        ]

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

    except Exception as e:
        logger.error(f"Error listing attachments: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{agent_id}/attachments/{file_id}")
async def get_attachment_details(
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Get detailed information about a specific attachment."""

    # Validate agent exists
    try:
        agent = get_agent_by_id(agent_id)
    except Exception:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    try:
        # Get attachment content
        file_content = await get_attachment_content(file_id)

        if not file_content:
            raise HTTPException(
                status_code=404, detail=f"Attachment not found: {file_id}"
            )

        metadata = file_content["metadata"]
        content = file_content["content"]

        # Verify attachment belongs to this agent
        if metadata["agent_id"] != agent_id:
            raise HTTPException(
                status_code=403, detail="Attachment belongs to different agent"
            )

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
                "text_preview": (
                    content["text"][:500] + "..."
                    if len(content["text"]) > 500
                    else content["text"]
                ),
                "structured": content.get("structured"),
                "full_text_length": len(content["text"]),
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting attachment details: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/{agent_id}/attachments/{file_id}")
async def update_attachment_metadata_endpoint(
    request: AttachmentUpdateRequest,
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Update metadata for a specific attachment."""

    # Validate agent exists
    try:
        agent = get_agent_by_id(agent_id)
    except Exception:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    try:
        # Get attachment metadata to verify ownership
        file_content = await get_attachment_content(file_id)

        if not file_content:
            raise HTTPException(
                status_code=404, detail=f"Attachment not found: {file_id}"
            )

        metadata = file_content["metadata"]

        # Verify attachment belongs to this agent
        if metadata["agent_id"] != agent_id:
            raise HTTPException(
                status_code=403, detail="Attachment belongs to different agent"
            )

        # Prepare updates dictionary
        updates = {}
        if request.conversation_id is not None:
            updates["conversation_id"] = request.conversation_id

        if not updates:
            raise HTTPException(
                status_code=400, detail="No valid update fields provided"
            )

        # Update metadata
        success = update_attachment_metadata(file_id, updates)

        if not success:
            raise HTTPException(
                status_code=500, detail="Failed to update attachment metadata"
            )

        logger.info(f"Updated attachment metadata {file_id} for agent {agent_id}")

        # Return updated metadata
        updated_file_content = await get_attachment_content(file_id)
        return {
            "message": f"Attachment {file_id} metadata updated successfully",
            "updated_metadata": (
                updated_file_content["metadata"] if updated_file_content else None
            ),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating attachment metadata: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{agent_id}/attachments/{file_id}")
async def delete_attachment_endpoint(
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Delete an attachment."""

    # Validate agent exists
    try:
        agent = get_agent_by_id(agent_id)
    except Exception:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    try:
        # Get attachment metadata to verify ownership
        file_content = await get_attachment_content(file_id)

        if not file_content:
            raise HTTPException(
                status_code=404, detail=f"Attachment not found: {file_id}"
            )

        metadata = file_content["metadata"]

        # Verify attachment belongs to this agent
        if metadata["agent_id"] != agent_id:
            raise HTTPException(
                status_code=403, detail="Attachment belongs to different agent"
            )

        # Delete the attachment
        success = await delete_attachment(file_id)

        if not success:
            raise HTTPException(status_code=500, detail="Failed to delete attachment")

        logger.info(f"Deleted attachment {file_id} for agent {agent_id}")

        return {"message": f"Attachment {file_id} deleted successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting attachment: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{agent_id}/attachments/{file_id}/content")
async def get_attachment_content_endpoint(
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Get full text content of an attachment for preview."""

    # Validate agent exists
    try:
        agent = get_agent_by_id(agent_id)
    except Exception:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    try:
        # Get attachment content
        file_content = await get_attachment_content(file_id)

        if not file_content:
            raise HTTPException(
                status_code=404, detail=f"Attachment not found: {file_id}"
            )

        metadata = file_content["metadata"]
        content = file_content["content"]

        # Verify attachment belongs to this agent
        if metadata["agent_id"] != agent_id:
            raise HTTPException(
                status_code=403, detail="Attachment belongs to different agent"
            )

        # Return full content in DocumentViewerModal format
        return {
            "filename": metadata["original_name"],
            "file_path": f"attachment/{file_id}",
            "content": content["text"],  # Full text content
            "size": metadata["file_size"],
            "last_modified": metadata["uploaded_at"],
            "file_type": metadata["file_type"].replace(
                ".", ""
            ),  # Remove dot for consistency
            "encoding": "utf-8",
            "summary": content["summary"],
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting attachment content: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{agent_id}/attachments/{file_id}/download")
async def download_attachment(
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID"),
):
    """Download the original attachment file."""
    from fastapi.responses import FileResponse

    # Validate agent exists
    try:
        agent = get_agent_by_id(agent_id)
    except Exception:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    try:
        # Get attachment metadata WITHOUT re-parsing content
        file_content = get_attachment_metadata(file_id)

        if not file_content:
            raise HTTPException(
                status_code=404, detail=f"Attachment not found: {file_id}"
            )

        metadata = file_content

        # Verify attachment belongs to this agent
        if metadata["agent_id"] != agent_id:
            raise HTTPException(
                status_code=403, detail="Attachment belongs to different agent"
            )

        # Try to find local file first with recovery search
        file_path = metadata.get("file_path")
        local_file_found = file_path and os.path.exists(file_path)

        if not local_file_found:
            # Look for files that match the original name pattern as fallback
            conversation_id = metadata.get("conversation_id", "unknown")
            possible_dirs = [
                f"uploads/attachments/{agent_id}_{conversation_id}",
                f"uploads/attachments/universal/{conversation_id}",
            ]
            import glob

            for upload_dir in possible_dirs:
                pattern = os.path.join(upload_dir, f"*{metadata['original_name']}")
                matching_files = glob.glob(pattern)
                if matching_files and os.path.exists(matching_files[0]):
                    file_path = matching_files[0]
                    local_file_found = True
                    break

        # Validate file (non-empty; for PDFs, magic header check)
        if local_file_found:
            try:
                is_pdf = str(metadata.get("original_name", "")).lower().endswith(".pdf")
                file_size = os.path.getsize(file_path)
                if file_size <= 0:
                    local_file_found = False
                elif is_pdf:
                    with open(file_path, "rb") as fh:
                        header = fh.read(4)
                    if header != b"%PDF":
                        logger.warning(
                            f"Invalid PDF header for {file_id} at {file_path}; attempting recovery search"
                        )
                        local_file_found = False
            except Exception as _:
                local_file_found = False

        if local_file_found:
            logger.info(
                f"Downloading attachment {file_id} from local file: {file_path}"
            )
            # Determine appropriate media type for inline rendering
            import mimetypes

            mime, _ = mimetypes.guess_type(metadata["original_name"])
            media_type = mime or "application/octet-stream"
            resp = FileResponse(
                path=file_path,
                filename=metadata["original_name"],
                media_type=media_type,
            )
            # Force inline display for images and PDFs
            if media_type.startswith("image/") or media_type == "application/pdf":
                resp.headers["Content-Disposition"] = (
                    f"inline; filename=\"{metadata['original_name']}\""
                )
            return resp

        # Try S3 if local file not found
        s3_key = metadata.get("s3_key")
        if s3_key:
            try:
                # Try to get registered S3 service first
                if ServiceRegistry.has("s3_service"):
                    s3_service = ServiceRegistry.get("s3_service")
                else:
                    # Try to create S3 service on-demand if we have S3 metadata
                    from framework.services.s3_service import get_s3_service
                    s3_service = get_s3_service()
                
                # Get file content directly from S3
                file_content = await s3_service.download_file(s3_key, return_content=True)
                
                # Determine appropriate media type for inline rendering
                import mimetypes
                mime, _ = mimetypes.guess_type(metadata["original_name"])
                media_type = mime or "application/octet-stream"
                
                from fastapi.responses import Response
                
                logger.info(
                    f"Serving download for attachment {file_id} from S3: {s3_key}"
                )
                
                # Create response with file content and proper headers
                response = Response(
                    content=file_content,
                    media_type=media_type,
                    headers={
                        "Content-Disposition": f"inline; filename=\"{metadata['original_name']}\"",
                        "Cache-Control": "public, max-age=3600"  # Cache for 1 hour
                    }
                )
                return response
            except Exception as e:
                logger.error(f"Error serving file from S3: {e}")

        raise HTTPException(
            status_code=404, detail="Original file not found in local storage or S3"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error downloading attachment: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Create additional router for universal attachments
universal_router = APIRouter(prefix="/api/attachments", tags=["universal-attachments"])


# Universal attachment upload (no agent requirement)
@universal_router.post("", response_model=AttachmentResponse)
async def upload_universal_attachment(
    conversation_id: str = Form(..., description="Conversation ID for the attachment"),
    file: UploadFile = File(..., description="File to upload"),
):
    """
    Upload and process file attachment universally (not tied to specific agent).

    The file will be parsed and prepared for inclusion in chat context.
    Supported file types: .txt, .pdf, .csv, .docx, .xlsx, .json, .jpg, .png, .webp
    """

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
        # Create uploads directory structure for universal attachments
        upload_dir = f"uploads/attachments/universal/{conversation_id}"
        os.makedirs(upload_dir, exist_ok=True)

        # Save uploaded file with unique name
        import uuid

        unique_filename = f"{uuid.uuid4()}_{file.filename}"
        file_path = os.path.join(upload_dir, unique_filename)

        # Write file content
        with open(file_path, "wb") as buffer:
            content = await file.read()

            # Double-check file size
            if len(content) > MAX_SIZE:
                raise HTTPException(
                    status_code=400,
                    detail=f"File too large: {len(content) / 1024 / 1024:.1f}MB (max: 5MB)",
                )

            buffer.write(content)

        logger.info(f"Saved universal uploaded file: {file_path}")

        # Process file through ingestion system with universal agent_id
        try:
            result = await ingest_file(
                file_path=file_path,
                original_filename=file.filename,
                agent_id="universal",  # Use universal agent_id
                conversation_id=conversation_id,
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
            # Clean up file on processing error
            if os.path.exists(file_path):
                os.remove(file_path)
            raise HTTPException(status_code=400, detail=str(e))

    except HTTPException:
        # Re-raise HTTP exceptions
        raise
    except Exception as e:
        # Clean up on unexpected error
        logger.error(f"Error processing universal upload: {e}")
        raise HTTPException(status_code=500, detail=f"Error processing file: {str(e)}")


# Universal attachment listing (no agent requirement)
@universal_router.get("", response_model=AttachmentListResponse)
async def list_universal_attachments(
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
        results = search_attachment_files(
            query=query if query is not None else "",
            file_type=file_type if file_type is not None else "",
            conversation_id=conversation_id if conversation_id is not None else "",
            agent_id="",  # Empty agent_id means search all
            limit=limit,
        )

        # Convert to response format
        attachments = [
            AttachmentResponse(
                file_id=str(att.get("file_id") or ""),
                original_name=str(att.get("original_name") or ""),
                file_type=str(att.get("file_type") or ""),
                file_size=int(att.get("file_size") or 0),
                estimated_tokens=int(att.get("estimated_tokens") or 0),
                summary=str(att.get("summary") or ""),
                uploaded_at=str(att.get("uploaded_at") or ""),
            )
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

    except Exception as e:
        logger.error(f"Error listing universal attachments: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Universal attachment details (no agent requirement)
@universal_router.get("/{file_id}")
async def get_universal_attachment_details(
    file_id: str = Path(..., description="The file ID")
):
    """Get detailed information about a specific attachment."""

    try:
        # Get attachment content (universal - no agent validation)
        file_content = await get_attachment_content(file_id)

        if not file_content:
            raise HTTPException(
                status_code=404, detail=f"Attachment not found: {file_id}"
            )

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
                "text_preview": (
                    content["text"][:500] + "..."
                    if len(content["text"]) > 500
                    else content["text"]
                ),
                "structured": content.get("structured"),
                "full_text_length": len(content["text"]),
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting universal attachment details: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Universal attachment content (no agent requirement)
@universal_router.get("/{file_id}/content")
async def get_universal_attachment_content(
    file_id: str = Path(..., description="The file ID")
):
    """Get full text content of an attachment for preview."""

    try:
        # Get attachment content (universal - no agent validation)
        file_content = await get_attachment_content(file_id)

        if not file_content:
            raise HTTPException(
                status_code=404, detail=f"Attachment not found: {file_id}"
            )

        metadata = file_content["metadata"]
        content = file_content["content"]

        # Return full content in DocumentViewerModal format
        return {
            "filename": metadata["original_name"],
            "file_path": f"attachment/{file_id}",
            "content": content["text"],  # Full text content
            "size": metadata["file_size"],
            "last_modified": metadata["uploaded_at"],
            "file_type": metadata["file_type"].replace(
                ".", ""
            ),  # Remove dot for consistency
            "encoding": "utf-8",
            "summary": content["summary"],
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting universal attachment content: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Universal attachment deletion (no agent requirement)
@universal_router.delete("/{file_id}")
async def delete_universal_attachment(
    file_id: str = Path(..., description="The file ID")
):
    """Delete an attachment."""

    try:
        # Get attachment metadata first to verify it exists
        file_content = await get_attachment_content(file_id)

        if not file_content:
            raise HTTPException(
                status_code=404, detail=f"Attachment not found: {file_id}"
            )

        # Delete the attachment (universal - no agent validation)
        success = await delete_attachment(file_id)

        if not success:
            raise HTTPException(status_code=500, detail="Failed to delete attachment")

        logger.info(f"Deleted universal attachment {file_id}")

        return {"message": f"Attachment {file_id} deleted successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting universal attachment: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Universal attachment download (no agent requirement)
@universal_router.get("/{file_id}/download")
async def download_universal_attachment(
    file_id: str = Path(..., description="The file ID")
):
    """Download the original attachment file."""
    from fastapi.responses import FileResponse

    try:
        # Get attachment metadata WITHOUT re-parsing content
        file_content = get_attachment_metadata(file_id)

        if not file_content:
            raise HTTPException(
                status_code=404, detail=f"Attachment not found: {file_id}"
            )

        metadata = file_content

        # Try to find local file first
        file_path = metadata.get("file_path")
        local_file_found = file_path and os.path.exists(file_path)

        if not local_file_found:
            # Handle both universal and agent-specific file storage as fallback
            conversation_id = metadata.get("conversation_id", "unknown")
            agent_id = metadata.get("agent_id", "unknown")

            # Try universal path first, then agent-specific paths
            possible_dirs = [
                f"uploads/attachments/universal/{conversation_id}",
                f"uploads/attachments/{agent_id}_{conversation_id}",
            ]

            for upload_dir in possible_dirs:
                # Look for files that match the original name pattern
                import glob

                pattern = os.path.join(upload_dir, f"*{metadata['original_name']}")
                matching_files = glob.glob(pattern)

                if matching_files and os.path.exists(matching_files[0]):
                    file_path = matching_files[0]
                    local_file_found = True
                    break

        # Validate file (non-empty; for PDFs, magic header check)
        if local_file_found:
            try:
                is_pdf = str(metadata.get("original_name", "")).lower().endswith(".pdf")
                file_size = os.path.getsize(file_path)
                if file_size <= 0:
                    local_file_found = False
                elif is_pdf:
                    with open(file_path, "rb") as fh:
                        header = fh.read(4)
                    if header != b"%PDF":
                        logger.warning(
                            f"Invalid PDF header for {file_id} at {file_path}; attempting recovery search"
                        )
                        local_file_found = False
            except Exception as _:
                local_file_found = False

        if local_file_found:
            logger.info(
                f"Downloading universal attachment {file_id} from local file: {file_path}"
            )
            # Determine appropriate media type for inline rendering
            import mimetypes

            mime, _ = mimetypes.guess_type(metadata["original_name"])
            media_type = mime or "application/octet-stream"
            resp = FileResponse(
                path=file_path,
                filename=metadata["original_name"],
                media_type=media_type,
            )
            # Force inline display for images and PDFs
            if media_type.startswith("image/") or media_type == "application/pdf":
                resp.headers["Content-Disposition"] = (
                    f"inline; filename=\"{metadata['original_name']}\""
                )
            return resp

        # Try S3 if local file not found
        s3_key = metadata.get("s3_key")
        if s3_key:
            try:
                # Try to get registered S3 service first
                if ServiceRegistry.has("s3_service"):
                    s3_service = ServiceRegistry.get("s3_service")
                else:
                    # Try to create S3 service on-demand if we have S3 metadata
                    from framework.services.s3_service import get_s3_service
                    s3_service = get_s3_service()
                
                # Get file content directly from S3
                file_content = await s3_service.download_file(s3_key, return_content=True)
                
                # Determine appropriate media type for inline rendering
                import mimetypes
                mime, _ = mimetypes.guess_type(metadata["original_name"])
                media_type = mime or "application/octet-stream"
                
                from fastapi.responses import Response
                
                logger.info(
                    f"Serving universal download for attachment {file_id} from S3: {s3_key}"
                )
                
                # Create response with file content and proper headers
                response = Response(
                    content=file_content,
                    media_type=media_type,
                    headers={
                        "Content-Disposition": f"inline; filename=\"{metadata['original_name']}\"",
                        "Cache-Control": "public, max-age=3600"  # Cache for 1 hour
                    }
                )
                return response
            except Exception as e:
                logger.error(f"Error serving file from S3: {e}")

        raise HTTPException(
            status_code=404, detail="Original file not found in local storage or S3"
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error downloading universal attachment: {e}")
        raise HTTPException(status_code=500, detail=str(e))
