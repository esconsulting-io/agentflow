"""
S3 Management Endpoints

Provides comprehensive S3 file management capabilities including:
- List files in S3 bucket
- Upload files directly to S3
- Migrate existing local files to S3
- Monitor S3 storage usage
- Manage S3 file lifecycle
"""

import os

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi import Path as FastAPIPath
from pydantic import BaseModel

from framework.attachments.ingestion import (
    load_metadata,
    save_metadata,
)
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry

logger = get_logger()

# Create router
router = APIRouter(prefix="/api/s3", tags=["s3-management"])


class S3FileInfo(BaseModel):
    """S3 file information."""

    key: str
    size: int
    size_mb: float
    last_modified: str
    content_type: str
    etag: str
    metadata: dict[str, str]


class S3BucketStats(BaseModel):
    """S3 bucket statistics."""

    total_files: int
    total_size_bytes: int
    total_size_mb: float
    attachments_count: int
    knowledge_bases_count: int
    query_results_count: int
    temp_files_count: int


class MigrationStatus(BaseModel):
    """File migration status."""

    total_files: int
    migrated_files: int
    failed_files: int
    errors: list[str]
    completed: bool


@router.get("/status")
async def get_s3_status():
    """Get S3 service status and connection info."""
    try:
        if not ServiceRegistry.has("s3_service"):
            return {
                "s3_available": False,
                "message": "S3 service not configured",
                "bucket": None,
            }

        s3_service = ServiceRegistry.get("s3_service")

        # Test connection with a simple list operation
        await s3_service.list_files(prefix="", max_keys=1)

        return {
            "s3_available": True,
            "message": "S3 service connected successfully",
            "bucket": s3_service.bucket_name,
            "region": s3_service.aws_region,
        }

    except Exception as e:
        logger.error(f"S3 status check failed: {e}")
        return {
            "s3_available": False,
            "message": f"S3 connection failed: {str(e)}",
            "bucket": None,
        }


@router.get("/files", response_model=list[S3FileInfo])
async def list_s3_files(
    prefix: str = Query("", description="File path prefix to filter by"),
    max_files: int = Query(
        100, ge=1, le=1000, description="Maximum number of files to return"
    ),
    file_type: str | None = Query(
        None,
        description="Filter by file type (attachments, knowledge_bases, query_results)",
    ),
):
    """List files in S3 bucket with optional filtering."""
    try:
        if not ServiceRegistry.has("s3_service"):
            raise HTTPException(status_code=503, detail="S3 service not available")

        s3_service = ServiceRegistry.get("s3_service")

        # Apply file type filter
        search_prefix = prefix
        if file_type:
            if file_type not in [
                "attachments",
                "knowledge_bases",
                "query_results",
                "temp",
            ]:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid file_type. Must be: attachments, knowledge_bases, query_results, or temp",
                )
            search_prefix = f"{file_type}/{prefix}" if prefix else file_type

        files = await s3_service.list_files(prefix=search_prefix, max_keys=max_files)

        # Convert to response format
        s3_files = []
        for file_info in files:
            s3_files.append(
                S3FileInfo(
                    key=file_info["key"],
                    size=file_info["size"],
                    size_mb=round(file_info["size"] / (1024 * 1024), 3),
                    last_modified=file_info["last_modified"],
                    content_type="application/octet-stream",  # Default, could be enhanced
                    etag=file_info["etag"],
                    metadata={},  # Could be enhanced to include S3 metadata
                )
            )

        logger.info(f"Listed {len(s3_files)} S3 files with prefix: {search_prefix}")
        return s3_files

    except Exception as e:
        logger.error(f"Error listing S3 files: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/stats", response_model=S3BucketStats)
async def get_s3_bucket_stats():
    """Get comprehensive S3 bucket statistics."""
    try:
        if not ServiceRegistry.has("s3_service"):
            raise HTTPException(status_code=503, detail="S3 service not available")

        s3_service = ServiceRegistry.get("s3_service")

        # Get files by category
        attachments = await s3_service.list_files(prefix="attachments/", max_keys=1000)
        kb_files = await s3_service.list_files(prefix="knowledge_bases/", max_keys=1000)
        query_results = await s3_service.list_files(
            prefix="query_results/", max_keys=1000
        )
        temp_files = await s3_service.list_files(prefix="temp/", max_keys=1000)

        # Calculate totals
        all_files = attachments + kb_files + query_results + temp_files
        total_size = sum(f["size"] for f in all_files)

        stats = S3BucketStats(
            total_files=len(all_files),
            total_size_bytes=total_size,
            total_size_mb=round(total_size / (1024 * 1024), 2),
            attachments_count=len(attachments),
            knowledge_bases_count=len(kb_files),
            query_results_count=len(query_results),
            temp_files_count=len(temp_files),
        )

        logger.info(
            f"S3 bucket stats: {stats.total_files} files, {stats.total_size_mb} MB"
        )
        return stats

    except Exception as e:
        logger.error(f"Error getting S3 stats: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/upload")
async def upload_file_to_s3(
    file_type: str = Form(
        ...,
        description="File type: attachments, knowledge_bases, query_results, or temp",
    ),
    path_components: str = Form(..., description="Path components separated by /"),
    file: UploadFile = File(..., description="File to upload"),
):
    """Upload a file directly to S3."""
    try:
        if not ServiceRegistry.has("s3_service"):
            raise HTTPException(status_code=503, detail="S3 service not available")

        s3_service = ServiceRegistry.get("s3_service")

        # Validate file type
        if file_type not in ["attachments", "knowledge_bases", "query_results", "temp"]:
            raise HTTPException(status_code=400, detail="Invalid file_type")

        # Save file temporarily
        temp_dir = "uploads/temp"
        os.makedirs(temp_dir, exist_ok=True)

        temp_file_path = os.path.join(temp_dir, file.filename)
        with open(temp_file_path, "wb") as buffer:
            content = await file.read()
            buffer.write(content)

        try:
            # Upload to S3
            path_parts = (
                path_components.strip("/").split("/")
                if path_components.strip("/")
                else []
            )
            s3_key = await s3_service.upload_file(
                temp_file_path,
                file_type,
                *path_parts,
                file.filename,
                metadata={
                    "original_name": file.filename,
                    "upload_method": "direct_s3_upload",
                    "file_type": file_type,
                },
            )

            # Get file info
            file_info = await s3_service.get_file_metadata(s3_key)

            return {
                "message": "File uploaded to S3 successfully",
                "s3_key": s3_key,
                "size": file_info["size"],
                "content_type": file_info["content_type"],
            }

        finally:
            # Clean up temp file
            if os.path.exists(temp_file_path):
                os.remove(temp_file_path)

    except Exception as e:
        logger.error(f"Error uploading file to S3: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/migrate-attachments", response_model=MigrationStatus)
async def migrate_attachments_to_s3():
    """Migrate existing local attachment files to S3."""
    try:
        if not ServiceRegistry.has("s3_service"):
            raise HTTPException(status_code=503, detail="S3 service not available")

        s3_service = ServiceRegistry.get("s3_service")

        # Load attachment metadata
        all_metadata = load_metadata()
        attachments = all_metadata.get("attachments", {})

        # Find attachments without S3 keys
        to_migrate = []
        for file_id, metadata in attachments.items():
            if not metadata.get("s3_key") and metadata.get("file_path"):
                local_path = metadata["file_path"]
                if os.path.exists(local_path):
                    to_migrate.append((file_id, metadata))

        migration_status = MigrationStatus(
            total_files=len(to_migrate),
            migrated_files=0,
            failed_files=0,
            errors=[],
            completed=False,
        )

        # Migrate files
        for file_id, metadata in to_migrate:
            try:
                local_path = metadata["file_path"]
                agent_id = metadata.get("agent_id", "unknown")
                conversation_id = metadata.get("conversation_id", "unknown")
                original_name = metadata.get("original_name", "unknown")

                # Determine S3 path structure
                if agent_id == "universal":
                    s3_key = await s3_service.upload_file(
                        local_path,
                        "attachments",
                        "universal",
                        conversation_id,
                        f"{file_id}_{original_name}",
                        metadata={
                            "file_id": file_id,
                            "agent_id": agent_id,
                            "conversation_id": conversation_id,
                            "migrated_from": "local_storage",
                        },
                    )
                else:
                    s3_key = await s3_service.upload_file(
                        local_path,
                        "attachments",
                        f"{agent_id}_{conversation_id}",
                        f"{file_id}_{original_name}",
                        metadata={
                            "file_id": file_id,
                            "agent_id": agent_id,
                            "conversation_id": conversation_id,
                            "migrated_from": "local_storage",
                        },
                    )

                # Update metadata with S3 key
                metadata["s3_key"] = s3_key
                migration_status.migrated_files += 1

                logger.info(f"Migrated attachment {file_id} to S3: {s3_key}")

            except Exception as e:
                error_msg = f"Failed to migrate {file_id}: {str(e)}"
                migration_status.errors.append(error_msg)
                migration_status.failed_files += 1
                logger.error(error_msg)

        # Save updated metadata
        if migration_status.migrated_files > 0:
            save_metadata(all_metadata)

        migration_status.completed = True

        logger.info(
            f"Migration completed: {migration_status.migrated_files} migrated, {migration_status.failed_files} failed"
        )
        return migration_status

    except Exception as e:
        logger.error(f"Error during migration: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/file/{file_key:path}")
async def delete_s3_file(
    file_key: str = FastAPIPath(..., description="S3 file key to delete"),
):
    """Delete a file from S3."""
    try:
        if not ServiceRegistry.has("s3_service"):
            raise HTTPException(status_code=503, detail="S3 service not available")

        s3_service = ServiceRegistry.get("s3_service")

        # Check if file exists
        exists = await s3_service.file_exists(file_key)
        if not exists:
            raise HTTPException(status_code=404, detail=f"File not found: {file_key}")

        # Delete file
        success = await s3_service.delete_file(file_key)

        if success:
            logger.info(f"Deleted S3 file: {file_key}")
            return {"message": f"File deleted successfully: {file_key}"}
        else:
            raise HTTPException(status_code=500, detail="Failed to delete file")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting S3 file: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/download/{file_key:path}")
async def get_s3_download_url(
    file_key: str = FastAPIPath(..., description="S3 file key"),
    expiration: int = Query(
        3600, ge=60, le=86400, description="URL expiration in seconds"
    ),
):
    """Generate a presigned download URL for an S3 file."""
    try:
        if not ServiceRegistry.has("s3_service"):
            raise HTTPException(status_code=503, detail="S3 service not available")

        s3_service = ServiceRegistry.get("s3_service")

        # Check if file exists
        exists = await s3_service.file_exists(file_key)
        if not exists:
            raise HTTPException(status_code=404, detail=f"File not found: {file_key}")

        # Generate presigned URL
        download_url = s3_service.generate_presigned_url(
            file_key, expiration=expiration
        )

        logger.info(f"Generated download URL for: {file_key}")
        return {
            "download_url": download_url,
            "expires_in": expiration,
            "file_key": file_key,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating download URL: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/import-attachments")
async def import_s3_attachments_to_metadata():
    """Import S3 attachment files into the local metadata system."""
    try:
        if not ServiceRegistry.has("s3_service"):
            raise HTTPException(status_code=503, detail="S3 service not available")

        s3_service = ServiceRegistry.get("s3_service")

        # List all attachment files in S3
        s3_files = await s3_service.list_files(prefix="attachments/", max_keys=1000)

        # Load existing metadata
        all_metadata = load_metadata()
        existing_attachments = all_metadata.get("attachments", {})

        imported_count = 0
        skipped_count = 0
        errors = []

        for s3_file in s3_files:
            try:
                s3_key = s3_file["key"]

                # Skip files that are already in metadata
                # Check by s3_key
                existing_by_s3_key = None
                for file_id, metadata in existing_attachments.items():
                    if metadata.get("s3_key") == s3_key:
                        existing_by_s3_key = file_id
                        break

                if existing_by_s3_key:
                    skipped_count += 1
                    continue

                # Get detailed metadata from S3
                file_metadata = await s3_service.get_file_metadata(s3_key)
                s3_metadata = file_metadata.get("metadata", {})

                # Parse S3 key to extract information
                # Format: attachments/{agent_id}/{conversation_id}/{file_id}_{original_name}
                # or attachments/{agent_id}_{conversation_id}/{file_id}_{original_name}
                key_parts = s3_key.split("/")
                if len(key_parts) < 3:
                    errors.append(f"Invalid S3 key format: {s3_key}")
                    continue

                # Extract path components
                path_components = key_parts[1:]  # Skip 'attachments/'

                # Try to determine agent_id, conversation_id, and filename
                if len(path_components) >= 3:
                    # Format: attachments/universal/{conversation_id}/{file_info}
                    agent_id = path_components[0]
                    conversation_id = path_components[1]
                    file_info = path_components[2]
                elif len(path_components) >= 2:
                    # Format: attachments/{agent_id}_{conversation_id}/{file_info}
                    combined_id = path_components[0]
                    if "_" in combined_id:
                        agent_id, conversation_id = combined_id.split("_", 1)
                    else:
                        agent_id = combined_id
                        conversation_id = "unknown"
                    file_info = path_components[1]
                else:
                    # Fallback
                    agent_id = "unknown"
                    conversation_id = "unknown"
                    file_info = path_components[-1] if path_components else "unknown"

                # Parse file_info (file_id_original_name)
                if "_" in file_info:
                    file_id, original_name = file_info.split("_", 1)
                else:
                    file_id = f"s3_import_{len(existing_attachments)}"
                    original_name = file_info

                # Determine file type from extension
                from pathlib import Path

                file_ext = Path(original_name).suffix.lower()
                if file_ext:
                    file_type = file_ext[1:]  # Remove leading dot
                else:
                    file_type = "unknown"

                # Create attachment metadata entry
                attachment_metadata = {
                    "file_id": file_id,
                    "original_name": original_name,
                    "file_type": file_type,
                    "file_size": s3_file["size"],
                    "agent_id": agent_id,
                    "conversation_id": conversation_id,
                    "uploaded_at": s3_file["last_modified"],
                    "estimated_tokens": 0,  # Will be calculated when first accessed
                    "summary": s3_metadata.get(
                        "summary", f"S3 imported file: {original_name}"
                    ),
                    "file_path": None,  # No local file path for S3-only files
                    "s3_key": s3_key,
                    "s3_imported": True,
                    "s3_metadata": s3_metadata,
                }

                # Add to metadata
                existing_attachments[file_id] = attachment_metadata
                imported_count += 1

                logger.info(f"Imported S3 attachment: {s3_key} -> {file_id}")

            except Exception as e:
                error_msg = f"Failed to import {s3_file['key']}: {str(e)}"
                errors.append(error_msg)
                logger.error(error_msg)

        # Save updated metadata
        if imported_count > 0:
            save_metadata(all_metadata)

        logger.info(
            f"S3 import completed: {imported_count} imported, {skipped_count} skipped, {len(errors)} errors"
        )

        return {
            "message": "S3 attachment import completed",
            "imported_count": imported_count,
            "skipped_count": skipped_count,
            "error_count": len(errors),
            "errors": errors[:10],  # Show first 10 errors
            "total_s3_files": len(s3_files),
        }

    except Exception as e:
        logger.error(f"Error during S3 attachment import: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/cleanup-temp")
async def cleanup_temp_files(
    older_than_hours: int = Query(
        24, ge=1, le=168, description="Delete temp files older than X hours"
    ),
):
    """Clean up temporary files in S3."""
    try:
        if not ServiceRegistry.has("s3_service"):
            raise HTTPException(status_code=503, detail="S3 service not available")

        s3_service = ServiceRegistry.get("s3_service")

        # List temp files
        temp_files = await s3_service.list_files(prefix="temp/", max_keys=1000)

        from datetime import datetime, timedelta, timezone

        cutoff_time = datetime.now(timezone.utc) - timedelta(hours=older_than_hours)

        deleted_files = []
        for file_info in temp_files:
            # Parse last modified time
            file_time = datetime.fromisoformat(
                file_info["last_modified"].replace("Z", "+00:00")
            )

            if file_time < cutoff_time:
                try:
                    await s3_service.delete_file(file_info["key"])
                    deleted_files.append(file_info["key"])
                except Exception as e:
                    logger.warning(
                        f"Failed to delete temp file {file_info['key']}: {e}"
                    )

        logger.info(
            f"Cleaned up {len(deleted_files)} temp files older than {older_than_hours} hours"
        )

        return {
            "message": "Cleanup completed",
            "files_deleted": len(deleted_files),
            "deleted_files": deleted_files[:10],  # Show first 10
            "total_temp_files": len(temp_files),
        }

    except Exception as e:
        logger.error(f"Error during temp file cleanup: {e}")
        raise HTTPException(status_code=500, detail=str(e))
