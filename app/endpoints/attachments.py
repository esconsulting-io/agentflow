"""
File Attachment Endpoints.

Handles file upload, processing, and management for agent conversations.
"""

import os
import shutil
import tempfile
from typing import List, Optional

from fastapi import APIRouter, HTTPException, UploadFile, File, Form, Path
from pydantic import BaseModel

from framework.attachments import ingest_file, get_attachment_content, search_attachment_files, delete_attachment, update_attachment_metadata
from framework.models.enums import FileType
from framework.logging.enhanced_logger import get_logger
from .shared import get_agent_by_id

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
    attachments: List[AttachmentResponse]
    total_count: int
    query_params: dict


class AttachmentUpdateRequest(BaseModel):
    """Request model for updating attachment metadata."""
    conversation_id: Optional[str] = None


@router.post("/{agent_id}/attachments", response_model=AttachmentResponse)
async def upload_attachment(
    agent_id: str = Path(..., description="The agent ID"),
    conversation_id: str = Form(..., description="Conversation ID for the attachment"),
    file: UploadFile = File(..., description="File to upload")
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
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")
    
    # Validate file type
    if not file.filename:
        raise HTTPException(status_code=400, detail="File must have a name")
    
    file_ext = os.path.splitext(file.filename)[1].lower()
    if not FileType.is_supported(file_ext):
        supported_types = ", ".join(FileType.get_supported_extensions())
        raise HTTPException(
            status_code=400, 
            detail=f"Unsupported file type: {file_ext}. Supported types: {supported_types}"
        )
    
    # Validate file size (check content-length if available)
    MAX_SIZE = 5 * 1024 * 1024  # 5MB
    if file.size and file.size > MAX_SIZE:
        raise HTTPException(
            status_code=400, 
            detail=f"File too large: {file.size / 1024 / 1024:.1f}MB (max: 5MB)"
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
                    detail=f"File too large: {len(content) / 1024 / 1024:.1f}MB (max: 5MB)"
                )
            
            buffer.write(content)
        
        logger.info(f"Saved uploaded file: {file_path}")
        
        # Process file through ingestion system
        try:
            result = await ingest_file(
                file_path=file_path,
                original_filename=file.filename,
                agent_id=agent_id,
                conversation_id=conversation_id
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
                uploaded_at=metadata["uploaded_at"]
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
    conversation_id: str = None,
    file_type: str = None,
    query: str = None,
    limit: int = 20
):
    """
    List attachments for an agent, optionally filtered by conversation, type, or name.
    """
    
    # Validate agent exists
    try:
        agent = get_agent_by_id(agent_id)
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")
    
    try:
        # Search attachments
        results = search_attachment_files(
            query=query or "",
            file_type=file_type or "",
            conversation_id=conversation_id or "",
            agent_id=agent_id,
            limit=limit
        )
        
        # Convert to response format
        attachments = [
            AttachmentResponse(
                file_id=att["file_id"],
                original_name=att["original_name"],
                file_type=att["file_type"],
                file_size=att["file_size"],
                estimated_tokens=att["estimated_tokens"],
                summary=att["summary"],
                uploaded_at=att["uploaded_at"]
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
                "limit": limit
            }
        )
        
    except Exception as e:
        logger.error(f"Error listing attachments: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{agent_id}/attachments/{file_id}")
async def get_attachment_details(
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID")
):
    """Get detailed information about a specific attachment."""
    
    # Validate agent exists
    try:
        agent = get_agent_by_id(agent_id)
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")
    
    try:
        # Get attachment content
        file_content = get_attachment_content(file_id)
        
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
                "estimated_tokens": metadata["estimated_tokens"]
            },
            "content": {
                "summary": content["summary"],
                "text_preview": content["text"][:500] + "..." if len(content["text"]) > 500 else content["text"],
                "structured": content.get("structured"),
                "full_text_length": len(content["text"])
            }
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
    file_id: str = Path(..., description="The file ID")
):
    """Update metadata for a specific attachment."""
    
    # Validate agent exists
    try:
        agent = get_agent_by_id(agent_id)
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")
    
    try:
        # Get attachment metadata to verify ownership
        file_content = get_attachment_content(file_id)
        
        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")
        
        metadata = file_content["metadata"]
        
        # Verify attachment belongs to this agent
        if metadata["agent_id"] != agent_id:
            raise HTTPException(status_code=403, detail="Attachment belongs to different agent")
        
        # Prepare updates dictionary
        updates = {}
        if request.conversation_id is not None:
            updates["conversation_id"] = request.conversation_id
        
        if not updates:
            raise HTTPException(status_code=400, detail="No valid update fields provided")
        
        # Update metadata
        success = update_attachment_metadata(file_id, updates)
        
        if not success:
            raise HTTPException(status_code=500, detail="Failed to update attachment metadata")
        
        logger.info(f"Updated attachment metadata {file_id} for agent {agent_id}")
        
        # Return updated metadata
        updated_file_content = get_attachment_content(file_id)
        return {
            "message": f"Attachment {file_id} metadata updated successfully",
            "updated_metadata": updated_file_content["metadata"] if updated_file_content else None
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating attachment metadata: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{agent_id}/attachments/{file_id}")
async def delete_attachment_endpoint(
    agent_id: str = Path(..., description="The agent ID"),
    file_id: str = Path(..., description="The file ID")
):
    """Delete an attachment."""
    
    # Validate agent exists
    try:
        agent = get_agent_by_id(agent_id)
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")
    
    try:
        # Get attachment metadata to verify ownership
        file_content = get_attachment_content(file_id)
        
        if not file_content:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")
        
        metadata = file_content["metadata"]
        
        # Verify attachment belongs to this agent
        if metadata["agent_id"] != agent_id:
            raise HTTPException(status_code=403, detail="Attachment belongs to different agent")
        
        # Delete the attachment
        success = delete_attachment(file_id)
        
        if not success:
            raise HTTPException(status_code=500, detail="Failed to delete attachment")
        
        logger.info(f"Deleted attachment {file_id} for agent {agent_id}")
        
        return {"message": f"Attachment {file_id} deleted successfully"}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting attachment: {e}")
        raise HTTPException(status_code=500, detail=str(e)) 