"""
S3 Management Endpoints

Provides comprehensive S3 file management capabilities including:
- List files in S3 bucket (tenant-scoped)
- Upload files directly to S3
- Migrate existing local files to S3
- Monitor S3 storage usage
- Manage S3 file lifecycle

All operations are scoped to the authenticated user's tenant bucket.
"""

import os

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path as FastAPIPath, Query, UploadFile
from pydantic import BaseModel

from app.endpoints.shared import MessageResponse
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.logging.enhanced_logger import get_logger
from framework.services.s3_service import get_s3_service

logger = get_logger()

# Router with authentication required for all routes
router = APIRouter(
    prefix="/s3",
    tags=["s3-management"],
)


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


@router.get("/status")
async def get_s3_status(current_user: Auth0User = Depends(get_current_user)):
    """Get S3 service status and connection info for the current tenant."""
    try:
        s3_service = get_s3_service(current_user.tenant_name)

        # Test connection with a simple list operation
        await s3_service.list_files(prefix="", max_keys=1)

        return {
            "s3_available": True,
            "message": "S3 service connected successfully",
            "bucket": s3_service.bucket_name,
            "tenant": s3_service.tenant,
            "region": s3_service.aws_region,
        }

    except (ConnectionError, TimeoutError, OSError) as e:
        logger.error(f"S3 status check failed for tenant {current_user.tenant_name}: {e}", exc_info=True)
        return {
            "s3_available": False,
            "message": f"S3 connection failed: {str(e)}",
            "bucket": None,
        }


@router.get("/files", response_model=list[S3FileInfo])
async def list_s3_files(
    current_user: Auth0User = Depends(get_current_user),
    prefix: str = Query("", description="File path prefix to filter by"),
    max_files: int = Query(100, ge=1, le=1000, description="Maximum number of files to return"),
    file_type: str | None = Query(
        None,
        description="Filter by file type (attachments, knowledge_bases, query_results)",
    ),
):
    """List files in S3 bucket with optional filtering (tenant-scoped)."""
    try:
        s3_service = get_s3_service(current_user.tenant_name)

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

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing S3 files: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.get("/stats", response_model=S3BucketStats)
async def get_s3_bucket_stats(current_user: Auth0User = Depends(get_current_user)):
    """Get comprehensive S3 bucket statistics (tenant-scoped)."""
    try:
        s3_service = get_s3_service(current_user.tenant_name)

        # Get files by category
        attachments = await s3_service.list_files(prefix="attachments/", max_keys=1000)
        kb_files = await s3_service.list_files(prefix="knowledge_bases/", max_keys=1000)
        query_results = await s3_service.list_files(prefix="query_results/", max_keys=1000)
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

        logger.info(f"S3 bucket stats: {stats.total_files} files, {stats.total_size_mb} MB")
        return stats

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting S3 stats: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.post("/upload")
async def upload_file_to_s3(
    current_user: Auth0User = Depends(get_current_user),
    file_type: str = Form(
        ...,
        description="File type: attachments, knowledge_bases, query_results, or temp",
    ),
    path_components: str = Form(..., description="Path components separated by /"),
    file: UploadFile = File(..., description="File to upload"),
):
    """Upload a file directly to S3 (tenant-scoped)."""
    try:
        s3_service = get_s3_service(current_user.tenant_name)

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
            path_parts = path_components.strip("/").split("/") if path_components.strip("/") else []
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

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error uploading file to S3: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.delete("/file/{file_key:path}", response_model=MessageResponse)
async def delete_s3_file(
    current_user: Auth0User = Depends(get_current_user),
    file_key: str = FastAPIPath(..., description="S3 file key to delete"),
):
    """Delete a file from S3 (tenant-scoped)."""
    try:
        s3_service = get_s3_service(current_user.tenant_name)

        # Check if file exists
        exists = await s3_service.file_exists(file_key)
        if not exists:
            raise HTTPException(status_code=404, detail=f"File not found: {file_key}")

        # Delete file
        success = await s3_service.delete_file(file_key)

        if success:
            logger.info(f"Deleted S3 file: {file_key}")
            return MessageResponse(message=f"File deleted successfully: {file_key}")
        else:
            raise HTTPException(status_code=500, detail="Failed to delete file")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting S3 file: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.get("/download/{file_key:path}")
async def get_s3_download_url(
    current_user: Auth0User = Depends(get_current_user),
    file_key: str = FastAPIPath(..., description="S3 file key"),
    expiration: int = Query(3600, ge=60, le=86400, description="URL expiration in seconds"),
):
    """Generate a presigned download URL for an S3 file (tenant-scoped)."""
    try:
        s3_service = get_s3_service(current_user.tenant_name)

        # Check if file exists
        exists = await s3_service.file_exists(file_key)
        if not exists:
            raise HTTPException(status_code=404, detail=f"File not found: {file_key}")

        # Generate presigned URL (sync — does not return a coroutine).
        download_url = s3_service.generate_presigned_url(file_key, expiration=expiration)

        logger.info(f"Generated download URL for: {file_key}")
        return {
            "download_url": download_url,
            "expires_in": expiration,
            "file_key": file_key,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating download URL: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.post("/cleanup-temp")
async def cleanup_temp_files(
    current_user: Auth0User = Depends(get_current_user),
    older_than_hours: int = Query(24, ge=1, le=168, description="Delete temp files older than X hours"),
):
    """Clean up temporary files in S3 (tenant-scoped)."""
    try:
        s3_service = get_s3_service(current_user.tenant_name)

        # List temp files
        temp_files = await s3_service.list_files(prefix="temp/", max_keys=1000)

        from datetime import datetime, timedelta, timezone

        cutoff_time = datetime.now(timezone.utc) - timedelta(hours=older_than_hours)

        deleted_files = []
        for file_info in temp_files:
            raw = file_info.get("last_modified")
            if not raw:
                # ListObjectsV2 always populates LastModified in practice; this
                # guard keeps one malformed page from aborting the whole cleanup
                # run rather than masking a real bug.
                logger.warning(f"S3 temp file missing last_modified, skipping: {file_info.get('key')}")
                continue
            file_time = datetime.fromisoformat(raw)

            if file_time < cutoff_time:
                try:
                    await s3_service.delete_file(file_info["key"])
                    deleted_files.append(file_info["key"])
                except OSError as e:
                    logger.warning(f"Failed to delete temp file {file_info['key']}: {e}")

        logger.info(f"Cleaned up {len(deleted_files)} temp files older than {older_than_hours} hours")

        return {
            "message": "Cleanup completed",
            "files_deleted": len(deleted_files),
            "deleted_files": deleted_files[:10],  # Show first 10
            "total_temp_files": len(temp_files),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error during temp file cleanup: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e
