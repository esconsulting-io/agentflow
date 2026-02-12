from fastapi import Depends, HTTPException, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from framework.knowledge.search_models import SearchParams
from framework.middleware.auth0_middleware import Auth0User, get_current_user


@router.get("/{id}/chunks/{chunk_id}")
async def get_chunk_details(
    id: str = Path(...),
    chunk_id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    kb = await get_kb_from_database(id)

    try:
        params = SearchParams(limit=1)
        search_results = await kb.search(chunk_id, params=params)
        if search_results:
            doc = search_results[0]
            chunk_details = {
                "chunk_id": chunk_id,
                "kb_name": id,
                "status": "found",
                "content": doc.content,
                "metadata": doc.metadata,
                "source_file": doc.metadata.get("source", "unknown"),
                "char_count": len(doc.content),
                "word_count": len(doc.content.split()),
                "score": doc.metadata.get("score", 0.0),
            }
        else:
            chunk_details = {
                "chunk_id": chunk_id,
                "kb_name": id,
                "status": "not_found",
                "message": f"Chunk with ID '{chunk_id}' not found in knowledge base '{id}'",
            }
    except Exception as e:
        logger.warning(f"Error searching for chunk '{chunk_id}': {e}")
        chunk_details = {
            "chunk_id": chunk_id,
            "kb_name": id,
            "status": "error",
            "message": f"Error retrieving chunk details: {str(e)}",
        }
    
    logger.info(f"Retrieved details for chunk '{chunk_id}' from KB '{id}'")
    return chunk_details
