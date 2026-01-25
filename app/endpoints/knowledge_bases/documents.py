"""Knowledge Base Document Management Endpoints"""

from fastapi import Depends, HTTPException, Path

from app.endpoints.knowledge_bases import logger, router
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.services.s3_service import get_s3_service
from app.endpoints.knowledge_bases.helpers import get_kb_from_database


@router.get("/{id}/documents")
async def list_kb_documents(
    id: str = Path(..., description="Knowledge base ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    List all documents in a knowledge base with their metadata.
    
    For PGVector KBs, shows document_id, chunk count, file hash, S3 key, etc.
    For FAISS KBs, returns empty list with warning.
    """
    kb = await get_kb_from_database(id)
    if not kb:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
    
    if kb.vector_db_type != "pgvector":
        return {
            "kb_id": id,
            "kb_name": kb.name,
            "vector_db_type": kb.vector_db_type,
            "documents": [],
            "message": "Document listing only supported for PGVector knowledge bases"
        }
    
    # Get documents from PGVector
    try:
        documents = await kb.vector_db.list_documents()
        
        return {
            "kb_id": id,
            "kb_name": kb.name,
            "vector_db_type": kb.vector_db_type,
            "total_documents": len(documents),
            "documents": documents
        }
    except Exception as e:
        logger.error(f"Error listing documents for KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{id}/documents/{document_id}")
async def delete_kb_document(
    id: str = Path(..., description="Knowledge base ID"),
    document_id: str = Path(..., description="Document ID to delete"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Delete a specific document from a knowledge base.
    
    Removes all chunks for the document. For PGVector KBs, also deletes
    from S3 if possible.
    """
    kb = await get_kb_from_database(id)
    if not kb:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
    
    if kb.vector_db_type != "pgvector":
        raise HTTPException(
            status_code=400,
            detail="Document deletion only supported for PGVector knowledge bases"
        )
    
    # Get document info
    doc_info = await kb.vector_db.get_document_info(document_id)
    if not doc_info:
        raise HTTPException(
            status_code=404,
            detail=f"Document '{document_id}' not found in knowledge base"
        )
    
    # Delete chunks from database
    deleted_count = await kb.vector_db.delete_document_chunks(document_id)
    
    # Try to delete from S3 if S3 key exists
    s3_deleted = False
    s3_key = doc_info.get("s3_key")
    if s3_key:
        try:
            s3_service = get_s3_service(current_user.tenant_name)
            s3_deleted = await s3_service.delete_file(s3_key)
            logger.info(f"Deleted S3 file: {s3_key}")
        except Exception as e:
            logger.warning(f"Failed to delete S3 file {s3_key}: {e}")
    
    return {
        "message": f"Document '{document_id}' deleted",
        "kb_id": id,
        "document_id": document_id,
        "chunks_deleted": deleted_count,
        "s3_deleted": s3_deleted,
        "s3_key": s3_key
    }
