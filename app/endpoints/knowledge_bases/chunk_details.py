from fastapi import HTTPException, Path  # type: ignore

from framework.knowledge.knowledge_base import KnowledgeBase

from . import logger, router


@router.get("/{id}/chunks/{chunk_id}")
async def get_chunk_details(id: str = Path(...), chunk_id: str = Path(...)):
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(
                status_code=404, detail=f"Knowledge base '{id}' not found"
            )

        try:
            search_results = await kb.search(chunk_id, top_k=1)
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
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting chunk details for '{chunk_id}' in KB '{id}': {e}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=500, detail=f"Error getting chunk details: {str(e)}"
        )
