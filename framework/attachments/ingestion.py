"""
File ingestion and metadata management for attachments.

Handles the processing pipeline: upload -> parse -> validate -> store metadata.
Metadata is stored in PostgreSQL database (attachments table).
"""

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from framework.attachments.parsers import get_parser
import litellm
from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import FileType
from framework.services.s3_service import get_s3_service

logger = get_logger()

# Configuration constants
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB
MAX_CONTEXT_TOKENS = 50_000  # Reasonable context limit
UPLOADS_DIR = "uploads/attachments"


def estimate_tokens(text: str, model: str = "gpt-5.2") -> int:
    """
    Fast token estimation using LiteLLM.

    Uses LiteLLM token counting for accurate counts.
    """
    target_model = model or DEFAULT_AGENT_LLM_MODEL
    try:
        return litellm.token_counter(model=target_model, text=text)
    except Exception as e:
        raise RuntimeError(f"Token counting failed for model '{target_model}': {e}") from e


async def ingest_file(
    file_path: str,
    original_filename: str,
    agent_id: str,
    conversation_id: str | None,
    tenant: str | None = None,
) -> dict[str, Any]:
    """
    Ingest file and return parsed content with metadata.

    Args:
        file_path: Path to the uploaded file
        original_filename: Original filename from upload
        agent_id: ID of the agent
        conversation_id: ID of the conversation
        tenant: Tenant name for S3 bucket scoping (optional for backwards compat)

    Returns:
        Dict with file_id, metadata, and content

    Raises:
        ValueError: If file is invalid or too large
    """

    # Validate file exists
    if not os.path.exists(file_path):
        raise ValueError(f"File not found: {file_path}")

    # Validate file size
    file_size = os.path.getsize(file_path)
    if file_size > MAX_FILE_SIZE:
        raise ValueError(f"File too large: {file_size / 1024 / 1024:.1f}MB " f"(max: {MAX_FILE_SIZE / 1024 / 1024}MB)")

    # Detect file type
    ext = Path(original_filename).suffix.lower()
    if not FileType.is_supported(ext):
        raise ValueError(f"Unsupported file type: {ext}")

    file_type = FileType(ext)

    try:
        # Parse file using appropriate parser
        parser = get_parser(file_path)
        parsed_content = await parser.parse(file_path)

        # Estimate tokens and validate context size
        estimated_tokens = estimate_tokens(parsed_content["text"])
        if estimated_tokens > MAX_CONTEXT_TOKENS:
            raise ValueError(f"File content too large: {estimated_tokens:,} tokens " f"(max: {MAX_CONTEXT_TOKENS:,})")

        # Generate unique file ID
        file_id = str(uuid.uuid4())

        # Upload to S3 if tenant is provided
        s3_key = None
        if tenant:
            try:
                s3_service = get_s3_service(tenant)
                
                # Use "unassigned" for S3 path when no conversation_id
                s3_conv_id = conversation_id or "unassigned"

                # Determine S3 path structure
                if agent_id == "universal":
                    s3_key = await s3_service.upload_file(
                        file_path,
                        "attachments",
                        "universal",
                        s3_conv_id,
                        f"{file_id}_{original_filename}",
                        metadata={
                            "file_id": file_id,
                            "agent_id": agent_id,
                            "conversation_id": conversation_id or "",
                            "original_name": original_filename,
                        },
                    )
                else:
                    s3_key = await s3_service.upload_file(
                        file_path,
                        "attachments",
                        f"{agent_id}_{s3_conv_id}",
                        f"{file_id}_{original_filename}",
                        metadata={
                            "file_id": file_id,
                            "agent_id": agent_id,
                            "conversation_id": conversation_id or "",
                            "original_name": original_filename,
                        },
                    )

                logger.info(f"Uploaded file to S3: {s3_key}")
            except Exception as e:
                logger.warning(f"Failed to upload to S3, keeping local file: {e}")

        # Create file metadata
        metadata = {
            "file_id": file_id,
            "original_name": original_filename,
            "file_type": file_type.value,
            "file_size": file_size,
            "agent_id": agent_id,
            "conversation_id": conversation_id,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "estimated_tokens": estimated_tokens,
            "summary": parsed_content["summary"],
            "file_path": file_path,
            "s3_key": s3_key,  # Store S3 key if available
        }

        # Store metadata in database
        await save_attachment_metadata(metadata, tenant=tenant)

        logger.info(
            f"Ingested file: {original_filename} ({file_type.value}) "
            f"-> {estimated_tokens:,} tokens for {agent_id}/{conversation_id}"
        )

        return {"file_id": file_id, "metadata": metadata, "content": parsed_content}

    except Exception as e:
        logger.error(f"Error ingesting file {original_filename}: {e}")
        raise


async def save_attachment_metadata(metadata: dict[str, Any], tenant: str | None = None) -> None:
    """Save metadata for a single attachment to database."""
    from framework.database.connection import get_database, set_current_tenant
    from framework.database.base import AttachmentData
    from framework.utils.datetime_utils import utc_now_naive
    
    # Set tenant context if provided (ensures correct DB for background tasks)
    if tenant:
        set_current_tenant(tenant)
    
    db = await get_database()
    
    # Parse uploaded_at if it's a string, ensure naive datetime for DB
    uploaded_at = metadata.get("uploaded_at")
    if isinstance(uploaded_at, str):
        parsed = datetime.fromisoformat(uploaded_at.replace("Z", "+00:00"))
        # Strip timezone info for TIMESTAMP WITHOUT TIME ZONE column
        uploaded_at = parsed.replace(tzinfo=None)
    elif uploaded_at is None:
        uploaded_at = utc_now_naive()
    elif hasattr(uploaded_at, 'tzinfo') and uploaded_at.tzinfo is not None:
        # Strip timezone if datetime is already parsed but tz-aware
        uploaded_at = uploaded_at.replace(tzinfo=None)
    
    attachment_data = AttachmentData(
        attachment_id=metadata["file_id"],
        conversation_id=metadata["conversation_id"],
        message_id=None,  # Will be linked when message is sent
        filename=metadata["original_name"],
        file_type=metadata["file_type"],
        file_size=metadata["file_size"],
        content_type=metadata.get("content_type"),
        file_path=metadata.get("file_path", ""),
        metadata={
            "agent_id": metadata.get("agent_id"),
            "estimated_tokens": metadata.get("estimated_tokens"),
            "summary": metadata.get("summary"),
            "s3_key": metadata.get("s3_key"),
        },
        uploaded_at=uploaded_at,
    )
    
    await db.create_attachment(attachment_data)
    logger.debug(f"Saved attachment {metadata['file_id']} to database")


async def get_attachment_metadata(file_id: str, tenant: str | None = None) -> dict[str, Any] | None:
    """Get metadata for a specific attachment from database."""
    from framework.database.connection import get_database, set_current_tenant
    
    # Set tenant context if provided
    if tenant:
        set_current_tenant(tenant)
    
    db = await get_database()
    attachment = await db.get_attachment(file_id)
    
    if not attachment:
        return None
    
    # Convert to dict format expected by callers
    return {
        "file_id": attachment.attachment_id,
        "original_name": attachment.filename,
        "file_type": attachment.file_type,
        "file_size": attachment.file_size,
        "conversation_id": attachment.conversation_id,
        "uploaded_at": attachment.uploaded_at.isoformat() if attachment.uploaded_at else None,
        "file_path": attachment.file_path,
        "agent_id": attachment.metadata.get("agent_id") if attachment.metadata else None,
        "estimated_tokens": attachment.metadata.get("estimated_tokens") if attachment.metadata else None,
        "summary": attachment.metadata.get("summary") if attachment.metadata else None,
        "s3_key": attachment.metadata.get("s3_key") if attachment.metadata else None,
    }


async def get_attachment_content(file_id: str, tenant: str | None = None) -> dict[str, Any] | None:
    """
    Get full content (metadata + parsed content) for an attachment from S3.

    Args:
        file_id: The attachment file ID
        tenant: Tenant name for S3 bucket scoping (required for S3 access)

    Returns:
        Dict with keys: 'metadata' and 'content', or None if not found
    """
    from framework.database.connection import set_current_tenant
    
    # Set tenant context if provided
    if tenant:
        set_current_tenant(tenant)
    
    metadata = await get_attachment_metadata(file_id, tenant=tenant)
    if not metadata:
        return None

    s3_key = metadata.get("s3_key")

    # Get file from S3 (no local fallback)
    if not s3_key:
        logger.warning(f"Attachment {file_id} has no S3 key")
        return None

    if not tenant:
        logger.warning(f"Tenant required to fetch attachment {file_id} from S3")
        return None

    try:
        s3_service = get_s3_service(tenant)

        # Download file from S3 to temp location
        temp_file_path = await s3_service.download_file(s3_key)

        # Parse the downloaded file
        parser = get_parser(temp_file_path)
        content = await parser.parse(temp_file_path)

        logger.info(f"Successfully retrieved attachment {file_id} from S3")

        # Clean up temp file
        try:
            os.remove(temp_file_path)
        except Exception:
            pass  # Don't fail if cleanup fails

        return {"metadata": metadata, "content": content}
    except Exception as e:
        logger.error(f"Error reading attachment from S3 {file_id}: {e}")
        return None


async def search_attachment_files(
    query: str = "",
    file_type: str = "",
    conversation_id: str = "",
    agent_id: str = "",
    limit: int = 10,
    tenant: str | None = None,
) -> list[dict[str, Any]]:
    """
    Search attachment files by various criteria.

    Args:
        query: Search query for filename
        file_type: Filter by file type (.pdf, .csv, etc.)
        conversation_id: Filter by conversation
        agent_id: Filter by agent (filtered in metadata)
        limit: Maximum number of results
        tenant: Tenant name for database scoping (optional)

    Returns:
        List of matching attachment metadata
    """
    from framework.database.connection import get_database, set_current_tenant
    
    # Set tenant context if provided
    if tenant:
        set_current_tenant(tenant)
    
    db = await get_database()
    attachments = await db.search_attachments(
        query=query,
        file_type=file_type if file_type else None,
        conversation_id=conversation_id if conversation_id else None,
        limit=limit,
    )
    
    # Convert to dict format and optionally filter by agent_id (stored in metadata)
    results = []
    for att in attachments:
        att_agent_id = att.metadata.get("agent_id") if att.metadata else None
        
        # Skip if agent_id filter is provided and doesn't match
        if agent_id and att_agent_id != agent_id:
            continue
            
        results.append({
            "file_id": att.attachment_id,
            "original_name": att.filename,
            "file_type": att.file_type,
            "file_size": att.file_size,
            "conversation_id": att.conversation_id,
            "uploaded_at": att.uploaded_at.isoformat() if att.uploaded_at else None,
            "file_path": att.file_path,
            "agent_id": att_agent_id,
            "estimated_tokens": att.metadata.get("estimated_tokens") if att.metadata else None,
            "summary": att.metadata.get("summary") if att.metadata else None,
            "s3_key": att.metadata.get("s3_key") if att.metadata else None,
        })
    
    return results[:limit]


async def delete_attachment(file_id: str, tenant: str | None = None) -> bool:
    """
    Delete an attachment and its metadata from database.

    Args:
        file_id: The attachment file ID
        tenant: Tenant name for S3 bucket scoping (optional)

    Returns:
        True if deleted successfully, False if not found
    """
    from framework.database.connection import get_database, set_current_tenant
    
    # Set tenant context if provided
    if tenant:
        set_current_tenant(tenant)
    
    metadata = await get_attachment_metadata(file_id, tenant=tenant)
    if not metadata:
        return False

    try:
        # Delete local file if it exists
        file_path = metadata.get("file_path")
        if file_path and os.path.exists(file_path):
            os.remove(file_path)
            logger.debug(f"Deleted local file: {file_path}")

        # Delete from S3 if S3 key exists and tenant provided
        s3_key = metadata.get("s3_key")
        if s3_key and tenant:
            try:
                s3_service = get_s3_service(tenant)
                await s3_service.delete_file(s3_key)
                logger.debug(f"Deleted S3 file: {s3_key}")
            except Exception as e:
                logger.warning(f"Failed to delete from S3: {e}")

        # Delete from database
        db = await get_database()
        deleted = await db.delete_attachment(file_id)
        if deleted:
            logger.info(f"Deleted attachment: {file_id}")
            return True

    except Exception as e:
        logger.error(f"Error deleting attachment {file_id}: {e}")

    return False


async def cleanup_old_attachments(days: int = 30, tenant: str | None = None) -> int:
    """
    Clean up attachments older than specified days.

    Args:
        days: Delete attachments older than this many days
        tenant: Tenant name for database scoping (optional)

    Returns:
        Number of attachments deleted
    """
    from datetime import timedelta
    from framework.database.connection import get_database, set_current_tenant
    
    # Set tenant context if provided
    if tenant:
        set_current_tenant(tenant)
    
    db = await get_database()
    # Use naive datetime for comparison with DB (TIMESTAMP WITHOUT TIME ZONE)
    cutoff_date = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    
    # Get all attachments and filter by date
    # Note: In production, this should be a database query with date filter
    all_attachments = await db.search_attachments(limit=10000)
    
    to_delete = []
    for att in all_attachments:
        try:
            if att.uploaded_at and att.uploaded_at < cutoff_date:
                to_delete.append(att.attachment_id)
        except (ValueError, AttributeError):
            # Invalid date format, consider for deletion
            to_delete.append(att.attachment_id)

    deleted_count = 0
    for file_id in to_delete:
        if await delete_attachment(file_id, tenant=tenant):
            deleted_count += 1

    if deleted_count > 0:
        logger.info(f"Cleaned up {deleted_count} old attachments (older than {days} days)")

    return deleted_count


async def link_attachment_to_message(file_id: str, message_id: str, tenant: str | None = None) -> bool:
    """
    Link an attachment to a message after the message is created.

    Args:
        file_id: File ID to update
        message_id: Message ID to link to
        tenant: Tenant name for database scoping (optional)

    Returns:
        True if updated successfully, False if not found
    """
    from framework.database.connection import get_database, set_current_tenant
    
    # Set tenant context if provided
    if tenant:
        set_current_tenant(tenant)
    
    db = await get_database()
    return await db.update_attachment_message(file_id, message_id)
