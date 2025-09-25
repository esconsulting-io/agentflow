from fastapi import HTTPException, Path  # type: ignore

from framework.knowledge.knowledge_base import KnowledgeBase

from app.endpoints.knowledge_bases import logger, router


@router.post("/{id}/refresh")
async def refresh_knowledge_base(id: str = Path(...)):
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(
                status_code=404, detail=f"Knowledge base '{id}' not found"
            )

        await kb.build_or_load()
        from datetime import datetime, timezone

        kb.source_info["last_updated"] = datetime.now(timezone.utc).isoformat()
        stats = kb.get_stats()
        result = {
            "message": f"Knowledge base '{id}' refresh completed",
            "name": kb.name,
            "files_processed": len(kb.source_paths),
            "chunks_updated": stats.get("total_chunks", 0),
            "status": "completed",
        }
        logger.info(f"Refreshed knowledge base '{id}'")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error refreshing knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"Error refreshing knowledge base: {str(e)}"
        )
