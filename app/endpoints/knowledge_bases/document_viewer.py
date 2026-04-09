"""Document viewer endpoint for fetching raw file content."""

from pathlib import Path

from fastapi import Depends, HTTPException, Query

from app.endpoints.knowledge_bases import doc_router, logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user


@doc_router.get("/document")
async def get_document(
    current_user: Auth0User = Depends(get_current_user),
    file_path: str = Query(..., description="S3 key or filename"),
    kb_id: str = Query(None, description="Optional KB ID for scoped lookup"),
):
    """Fetch a document's raw content for the viewer modal."""
    filename = Path(file_path).name

    try:
        from framework.services.s3_service import get_s3_service

        s3_service = get_s3_service(current_user.tenant_name)

        if kb_id:
            s3_key = f"knowledge_bases/{kb_id}/{filename}"
        else:
            import sqlalchemy as sa

            from framework.database.connection import get_database

            db = await get_database()
            async with db.async_session_factory() as session:
                result = await session.execute(
                    sa.text("SELECT s3_key FROM kb_documents WHERE source_file LIKE :pattern LIMIT 1"),
                    {"pattern": f"%{filename}"},
                )
                row = result.first()
                if not row:
                    raise HTTPException(status_code=404, detail=f"Document not found: {filename}")
                s3_key = row[0]

        content_bytes = await s3_service.download_file(s3_key, return_content=True)

        try:
            content_text = content_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="Binary files not supported in viewer") from None

        size = len(content_bytes)
        last_modified = None
        try:
            s3_metadata = await s3_service.get_file_metadata(s3_key)
            size = s3_metadata.get("size", size)
            last_modified = s3_metadata.get("last_modified")
        except OSError:
            pass

        suffix = Path(filename).suffix.lstrip(".")
        return {
            "filename": filename,
            "file_path": file_path,
            "content": content_text,
            "size": size,
            "last_modified": last_modified,
            "file_type": suffix.upper() if suffix else "UNKNOWN",
            "encoding": "utf-8",
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching document '{filename}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error fetching document: {str(e)}") from e
