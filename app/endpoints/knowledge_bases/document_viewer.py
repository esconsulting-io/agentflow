"""Document viewer endpoint for fetching raw files from S3"""

from fastapi import HTTPException, Query, Response
from fastapi.responses import PlainTextResponse

from app.endpoints.knowledge_bases import doc_router, logger
from framework.services import ServiceRegistry


@doc_router.get("/document")
async def get_document(
    file_path: str = Query(..., description="File path or S3 key"),
    kb_id: str = Query(None, description="Optional KB ID for scoped lookup"),
):
    """
    Fetch a document's raw content from S3.
    
    This endpoint retrieves the original file content for viewing/downloading.
    Files are stored in S3, so we fetch from there rather than local filesystem.
    
    Args:
        file_path: Original file path (will be converted to S3 key)
        kb_id: Optional KB ID to scope the lookup
        
    Returns:
        Raw file content with appropriate content type
    """
    try:
        s3_service = ServiceRegistry.get("s3_service")
        if not s3_service:
            raise HTTPException(
                status_code=503,
                detail="S3 service not available. Files are stored in S3 and cannot be retrieved without S3 configuration."
            )
        
        # Convert file_path to S3 key
        # File path format: /Users/.../agentflow/knowledge_bases/filename.txt
        # S3 key format: knowledge_bases/{kb_id}/filename.txt
        from pathlib import Path
        filename = Path(file_path).name
        
        # Try to find the S3 key - if kb_id provided, use it directly
        if kb_id:
            s3_key = f"knowledge_bases/{kb_id}/{filename}"
        else:
            # Search for the file in database to get proper S3 key
            from framework.database.connection import get_database
            import sqlalchemy as sa
            
            db = await get_database()
            async with db.async_session_factory() as session:
                result = await session.execute(
                    sa.text("SELECT s3_key FROM kb_documents WHERE source_file LIKE :pattern LIMIT 1"),
                    {"pattern": f"%{filename}"}
                )
                row = result.first()
                if row:
                    s3_key = row[0]
                else:
                    raise HTTPException(status_code=404, detail=f"Document not found: {filename}")
        
        logger.info(f"Fetching document from S3: {s3_key}")
        
        # Fetch from S3
        try:
            content_bytes = await s3_service.download_file(s3_key, return_content=True)
        except Exception as e:
            logger.error(f"Failed to fetch {s3_key} from S3: {e}")
            raise HTTPException(
                status_code=404,
                detail=f"Document not found in S3: {filename}"
            ) from e
        
        # Get file metadata
        try:
            s3_metadata = await s3_service.get_file_metadata(s3_key)
            size = s3_metadata.get("size", len(content_bytes))
            last_modified = s3_metadata.get("last_modified")
        except Exception:
            size = len(content_bytes)
            last_modified = None
        
        # Decode content (assuming text files)
        try:
            content_text = content_bytes.decode("utf-8")
        except UnicodeDecodeError:
            # Binary file - return as base64 or error for now
            raise HTTPException(
                status_code=400,
                detail=f"Binary files not yet supported in viewer. Please download instead."
            )
        
        # Extract file type
        suffix = Path(filename).suffix.lstrip(".")
        file_type = suffix.upper() if suffix else "UNKNOWN"
        
        logger.info(f"Returning document {filename} ({len(content_bytes)} bytes)")
        
        # Return JSON format matching DocumentViewerModal expectations
        return {
            "filename": filename,
            "file_path": file_path,
            "content": content_text,
            "size": size,
            "last_modified": last_modified,
            "file_type": file_type,
            "encoding": "utf-8",
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching document: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Error fetching document: {str(e)}"
        ) from e

