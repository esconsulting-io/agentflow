from fastapi import Depends, HTTPException, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.utils.file_utils import cleanup_kb_data


@router.delete("/{id}")
async def delete_knowledge_base(
    id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    kb = await get_kb_from_database(id)

    # Remove from in-memory registry (tenant-scoped)
    tenant_key = KnowledgeBase._tenant_key()
    tenant_kbs = KnowledgeBase._knowledge_bases.get(tenant_key, {})
    tenant_kbs.pop(kb.id, None)
    tenant_names = KnowledgeBase._name_to_id.get(tenant_key, {})
    tenant_names.pop(kb.name, None)

    # Delete from database (PostgreSQL + vector chunks)
    try:
        from framework.database.connection import get_database
        from framework.database.migration_models import KnowledgeBaseModel
        import sqlalchemy as sa
        
        db = await get_database()
        
        # Delete chunks first (FK constraint)
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("DELETE FROM kb_documents WHERE kb_id = :kb_id"),
                {"kb_id": kb.id}
            )
            await session.commit()
        
        # Delete KB record
        async with db.async_session_factory() as session:
            await session.execute(
                sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb.id)
            )
            await session.commit()
        
        logger.info(f"Deleted KB '{kb.name}' (ID: {kb.id}) from database")
    except Exception as e:
        logger.warning(f"Could not delete KB from database: {e}")

    # Cleanup local files
    await cleanup_kb_data(kb.name)
    logger.info(f"Deleted knowledge base '{id}'")
    return {"message": f"Knowledge base '{id}' deleted successfully"}
