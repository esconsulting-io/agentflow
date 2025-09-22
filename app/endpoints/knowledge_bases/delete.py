from fastapi import HTTPException, Path  # type: ignore

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.utils.file_utils import cleanup_kb_data

from . import logger, router


@router.delete("/{id}")
async def delete_knowledge_base(id: str = Path(...)):
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(
                status_code=404, detail=f"Knowledge base '{id}' not found"
            )

        if kb.id in KnowledgeBase._knowledge_bases:
            del KnowledgeBase._knowledge_bases[kb.id]
        if kb.name in KnowledgeBase._name_to_id:
            del KnowledgeBase._name_to_id[kb.name]

        await cleanup_kb_data(kb.name)
        logger.info(f"Deleted knowledge base '{id}'")
        return {"message": f"Knowledge base '{id}' deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"Error deleting knowledge base: {str(e)}"
        )
