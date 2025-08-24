"""
File ingestion and metadata management for attachments.

Handles the processing pipeline: upload -> parse -> validate -> store metadata.
"""

import os
import json
import uuid
from datetime import datetime
from typing import Dict, Any, Optional, List
from pathlib import Path

from framework.models.enums import FileType
from framework.logging.enhanced_logger import get_logger
from framework.llm.token_counter import default_token_counter
from framework.services import ServiceRegistry
from .parsers import get_parser

logger = get_logger()

# Configuration constants
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB
MAX_CONTEXT_TOKENS = 50_000      # Reasonable context limit
UPLOADS_DIR = "uploads/attachments"
METADATA_FILE = "metadata.json"


def ensure_uploads_directory() -> str:
    """Ensure uploads directory exists and return path."""
    uploads_path = Path(UPLOADS_DIR)
    uploads_path.mkdir(parents=True, exist_ok=True)
    return str(uploads_path)


def get_metadata_file_path() -> str:
    """Get path to metadata file."""
    uploads_dir = ensure_uploads_directory()
    return os.path.join(uploads_dir, METADATA_FILE)


def load_metadata() -> Dict[str, Any]:
    """Load attachment metadata from file."""
    metadata_path = get_metadata_file_path()
    
    if not os.path.exists(metadata_path):
        return {"attachments": {}}
    
    try:
        with open(metadata_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Error loading metadata: {e}")
        return {"attachments": {}}


def save_metadata(metadata: Dict[str, Any]) -> None:
    """Save attachment metadata to file."""
    metadata_path = get_metadata_file_path()
    
    try:
        with open(metadata_path, 'w', encoding='utf-8') as f:
            json.dump(metadata, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Error saving metadata: {e}")
        raise


def estimate_tokens(text: str, model: str = "gpt-4o") -> int:
    """Estimate token count for text content."""
    return default_token_counter.count_tokens(text, model)


async def ingest_file(
    file_path: str, 
    original_filename: str,
    agent_id: str, 
    conversation_id: str
) -> Dict[str, Any]:
    """
    Ingest file and return parsed content with metadata.
    
    Args:
        file_path: Path to the uploaded file
        original_filename: Original filename from upload
        agent_id: ID of the agent
        conversation_id: ID of the conversation
        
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
        raise ValueError(
            f"File too large: {file_size / 1024 / 1024:.1f}MB "
            f"(max: {MAX_FILE_SIZE / 1024 / 1024}MB)"
        )
    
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
            raise ValueError(
                f"File content too large: {estimated_tokens:,} tokens "
                f"(max: {MAX_CONTEXT_TOKENS:,})"
            )
        
        # Generate unique file ID
        file_id = str(uuid.uuid4())
        
        # Upload to S3 if available
        s3_key = None
        try:
            if ServiceRegistry.has('s3_service'):
                s3_service = ServiceRegistry.get('s3_service')
                
                # Determine S3 path structure
                if agent_id == "universal":
                    s3_key = await s3_service.upload_file(
                        file_path,
                        "attachments",
                        "universal",
                        conversation_id,
                        f"{file_id}_{original_filename}",
                        metadata={
                            "file_id": file_id,
                            "agent_id": agent_id,
                            "conversation_id": conversation_id,
                            "original_name": original_filename
                        }
                    )
                else:
                    s3_key = await s3_service.upload_file(
                        file_path,
                        "attachments",
                        f"{agent_id}_{conversation_id}",
                        f"{file_id}_{original_filename}",
                        metadata={
                            "file_id": file_id,
                            "agent_id": agent_id,
                            "conversation_id": conversation_id,
                            "original_name": original_filename
                        }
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
            "uploaded_at": datetime.utcnow().isoformat(),
            "estimated_tokens": estimated_tokens,
            "summary": parsed_content["summary"],
            "file_path": file_path,  # Keep local path for backward compatibility
            "s3_key": s3_key  # Store S3 key if available
        }
        
        # Store metadata
        save_attachment_metadata(metadata)
        
        logger.info(
            f"Ingested file: {original_filename} ({file_type.value}) "
            f"-> {estimated_tokens:,} tokens for {agent_id}/{conversation_id}"
        )
        
        return {
            "file_id": file_id,
            "metadata": metadata,
            "content": parsed_content
        }
        
    except Exception as e:
        logger.error(f"Error ingesting file {original_filename}: {e}")
        raise


def save_attachment_metadata(metadata: Dict[str, Any]) -> None:
    """Save metadata for a single attachment."""
    all_metadata = load_metadata()
    file_id = metadata["file_id"]
    all_metadata["attachments"][file_id] = metadata
    save_metadata(all_metadata)


def get_attachment_metadata(file_id: str) -> Optional[Dict[str, Any]]:
    """Get metadata for a specific attachment."""
    all_metadata = load_metadata()
    return all_metadata["attachments"].get(file_id)


async def get_attachment_content(file_id: str) -> Optional[Dict[str, Any]]:
    """
    Get full content (metadata + parsed content) for an attachment.
    
    Returns:
        Dict with keys: 'metadata' and 'content', or None if not found
    """
    metadata = get_attachment_metadata(file_id)
    if not metadata:
        return None
    
    file_path = metadata.get("file_path")
    s3_key = metadata.get("s3_key")
    
    # Try local file first. If missing, attempt to locate by filename in known upload dirs.
    if file_path and os.path.exists(file_path):
        try:
            parser = get_parser(file_path)
            content = await parser.parse(file_path)
            return {"metadata": metadata, "content": content}
        except Exception as e:
            logger.warning(f"Error reading local file for attachment {file_id}: {e}")
    else:
        # Attempt recovery: search by original filename in expected local directories
        try:
            original_name = metadata.get("original_name")
            conversation_id = metadata.get("conversation_id", "unknown")
            agent_id = metadata.get("agent_id", "unknown")
            candidate_dirs = [
                os.path.join(UPLOADS_DIR, f"{agent_id}_{conversation_id}"),
                os.path.join(UPLOADS_DIR, "universal", conversation_id),
            ]
            for directory in candidate_dirs:
                if os.path.isdir(directory):
                    import glob
                    pattern = os.path.join(directory, f"*{original_name}")
                    matches = glob.glob(pattern)
                    if matches:
                        recovered_path = matches[0]
                        logger.info(f"Recovered local path for attachment {file_id}: {recovered_path}")
                        # Update metadata with recovered path for future calls
                        metadata["file_path"] = recovered_path
                        save_attachment_metadata(metadata)
                        parser = get_parser(recovered_path)
                        content = await parser.parse(recovered_path)
                        return {"metadata": metadata, "content": content}
        except Exception as e:
            logger.debug(f"Local recovery search failed for {file_id}: {e}")
    
    # Try S3 if local file not available and S3 key exists
    if s3_key and ServiceRegistry.has('s3_service'):
        try:
            s3_service = ServiceRegistry.get('s3_service')
            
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
            
            return {
                "metadata": metadata,
                "content": content
            }
        except Exception as e:
            logger.error(f"Error reading attachment from S3 {file_id}: {e}")
    
    logger.warning(f"File not found for attachment {file_id} in local storage or S3")
    return None


def search_attachment_files(
    query: str = "",
    file_type: str = "",
    conversation_id: str = "",
    agent_id: str = "",
    limit: int = 10
) -> List[Dict[str, Any]]:
    """
    Search attachment files by various criteria.
    
    Args:
        query: Search query for filename
        file_type: Filter by file type (.pdf, .csv, etc.)
        conversation_id: Filter by conversation
        agent_id: Filter by agent
        limit: Maximum number of results
        
    Returns:
        List of matching attachment metadata
    """
    all_metadata = load_metadata()
    attachments = list(all_metadata["attachments"].values())
    
    # Apply filters
    filtered = []
    
    for attachment in attachments:
        # Query filter (search in filename)
        if query and query.lower() not in attachment["original_name"].lower():
            continue
            
        # File type filter
        if file_type and attachment["file_type"] != file_type:
            continue
            
        # Conversation filter
        if conversation_id and attachment["conversation_id"] != conversation_id:
            continue
            
        # Agent filter (skip if agent_id is empty for universal search)
        if agent_id and attachment["agent_id"] != agent_id:
            continue
            
        filtered.append(attachment)
    
    # Sort by upload time (newest first)
    filtered.sort(key=lambda x: x["uploaded_at"], reverse=True)
    
    # Apply limit
    return filtered[:limit]


async def delete_attachment(file_id: str) -> bool:
    """
    Delete an attachment and its metadata.
    
    Returns:
        True if deleted successfully, False if not found
    """
    metadata = get_attachment_metadata(file_id)
    if not metadata:
        return False
    
    try:
        # Delete local file if it exists
        file_path = metadata.get("file_path")
        if file_path and os.path.exists(file_path):
            os.remove(file_path)
            logger.debug(f"Deleted local file: {file_path}")
        
        # Delete from S3 if S3 key exists
        s3_key = metadata.get("s3_key")
        if s3_key and ServiceRegistry.has('s3_service'):
            try:
                s3_service = ServiceRegistry.get('s3_service')
                await s3_service.delete_file(s3_key)
                logger.debug(f"Deleted S3 file: {s3_key}")
            except Exception as e:
                logger.warning(f"Failed to delete from S3: {e}")
        
        # Remove from metadata
        all_metadata = load_metadata()
        if file_id in all_metadata["attachments"]:
            del all_metadata["attachments"][file_id]
            save_metadata(all_metadata)
            logger.info(f"Deleted attachment: {file_id}")
            return True
            
    except Exception as e:
        logger.error(f"Error deleting attachment {file_id}: {e}")
    
    return False


def cleanup_old_attachments(days: int = 30) -> int:
    """
    Clean up attachments older than specified days.
    
    Returns:
        Number of attachments deleted
    """
    from datetime import timedelta
    
    cutoff_date = datetime.utcnow() - timedelta(days=days)
    all_metadata = load_metadata()
    
    to_delete = []
    for file_id, metadata in all_metadata["attachments"].items():
        try:
            upload_date = datetime.fromisoformat(metadata["uploaded_at"])
            if upload_date < cutoff_date:
                to_delete.append(file_id)
        except (ValueError, KeyError):
            # Invalid date format, consider for deletion
            to_delete.append(file_id)
    
    deleted_count = 0
    for file_id in to_delete:
        if delete_attachment(file_id):
            deleted_count += 1
    
    if deleted_count > 0:
        logger.info(f"Cleaned up {deleted_count} old attachments (older than {days} days)")
    
    return deleted_count 


def update_attachment_metadata(
    file_id: str,
    updates: Dict[str, Any]
) -> bool:
    """
    Update metadata for an attachment.
    
    Args:
        file_id: File ID to update
        updates: Dictionary of fields to update (only certain fields allowed)
        
    Returns:
        True if updated successfully, False if not found
    """
    metadata = get_attachment_metadata(file_id)
    if not metadata:
        return False
    
    # Define allowed update fields (for security)
    allowed_fields = {
        'conversation_id',
        # Add other fields that can be updated if needed
        # Note: file content and parsing results shouldn't be updated
    }
    
    # Apply updates for allowed fields only
    updated = False
    for field, value in updates.items():
        if field in allowed_fields and field in metadata:
            if metadata[field] != value:
                metadata[field] = value
                updated = True
                logger.debug(f"Updated {field} for attachment {file_id}")
    
    if updated:
        # Save the updated metadata
        save_attachment_metadata(metadata)
        logger.info(f"Updated attachment metadata for {file_id}")
    
    return updated 