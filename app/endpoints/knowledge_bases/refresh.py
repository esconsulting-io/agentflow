from fastapi import Depends, HTTPException, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from framework.utils.datetime_utils import utc_now_naive


@router.post("/{id}/refresh")
async def refresh_knowledge_base(
    id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    kb = await get_kb_from_database(id)

    # Refresh from S3 incrementally
    if not (hasattr(kb, '_db_backed') and kb._db_backed):
        raise HTTPException(
            status_code=400,
            detail="Knowledge base is not database-backed. Only PGVector KBs with S3 storage support refresh."
        )
    
    logger.info(f"Refreshing PGVector KB '{kb.name}' from S3 incrementally")
    refresh_result = await kb.refresh_from_s3()
    
    kb.updated_at = utc_now_naive()
    
    result = {
        "message": f"Knowledge base '{id}' refresh completed",
        "name": kb.name,
        "added": refresh_result.get("added", 0),
        "updated": refresh_result.get("updated", 0),
        "skipped": refresh_result.get("skipped", 0),
        "errors": refresh_result.get("errors", 0),
        "total_chunks": refresh_result.get("total_chunks", 0),
        "status": "completed",
    }
    logger.info(f"Refreshed PGVector KB '{id}' incrementally: {refresh_result}")
    return result


@router.post("/{id}/documents/{document_id}/refresh")
async def refresh_single_document(
    id: str = Path(..., description="Knowledge base ID"),
    document_id: str = Path(..., description="Document ID to refresh"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Refresh a single document in a knowledge base.
    
    Only works for PGVector KBs with S3 storage. Downloads the file,
    checks if it changed, and re-processes only if needed.
    """
    kb = await get_kb_from_database(id)
    if not kb:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
    
    if kb.vector_db_type != "pgvector":
        raise HTTPException(
            status_code=400,
            detail="Single document refresh only supported for PGVector knowledge bases"
        )
    
    if not (hasattr(kb, '_db_backed') and kb._db_backed):
        raise HTTPException(
            status_code=400,
            detail="Knowledge base is not database-backed"
        )
    
    # Get document info to find S3 key
    doc_info = await kb.vector_db.get_document_info(document_id)
    if not doc_info:
        raise HTTPException(
            status_code=404,
            detail=f"Document '{document_id}' not found in knowledge base"
        )
    
    s3_key = doc_info.get("s3_key")
    if not s3_key:
        raise HTTPException(
            status_code=400,
            detail=f"Document '{document_id}' has no S3 key"
        )
    
    # Process the file
    logger.info(f"Refreshing document '{document_id}' from S3 key: {s3_key}")
    result = await kb.process_file_incrementally(s3_key, force_reprocess=False)
    
    return {
        "message": f"Document '{document_id}' refresh completed",
        "kb_name": kb.name,
        "document_id": document_id,
        "status": result.get("status"),
        "chunk_count": result.get("chunk_count", 0),
        "file_hash": result.get("file_hash"),
    }
