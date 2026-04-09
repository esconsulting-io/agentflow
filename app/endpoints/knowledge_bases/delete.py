from fastapi import Depends, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from app.endpoints.shared import MessageResponse
from framework.knowledge import kb_registry
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.utils.file_utils import cleanup_kb_data


@router.delete("/{id}", response_model=MessageResponse)
async def delete_knowledge_base(
    id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    kb = await get_kb_from_database(id)

    kb_registry.unregister(kb_id=kb.id, kb_name=kb.name)

    try:
        import sqlalchemy as sa

        from framework.database.connection import get_database
        from framework.database.migration_models import KnowledgeBaseModel

        db = await get_database()

        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM kb_documents WHERE kb_id = :kb_id"), {"kb_id": kb.id})
            await session.execute(sa.text("DELETE FROM agent_kbs WHERE kb_id = CAST(:kb_id AS uuid)"), {"kb_id": kb.id})
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb.id))
            await session.commit()

        logger.info(f"Deleted KB '{kb.name}' (ID: {kb.id}) from database")
    except (RuntimeError, OSError) as e:
        logger.warning(f"Could not delete KB from database: {e}")

    # Delete S3 files under knowledge_bases/{kb_id}/
    try:
        from framework.database.connection import get_current_tenant
        from framework.services.s3_service import get_s3_service

        tenant = get_current_tenant()
        if tenant:
            deleted = await get_s3_service(tenant).delete_kb_files(kb.id)
            if deleted:
                logger.info(f"Deleted {deleted} S3 files for KB '{kb.id}'")
    except (ConnectionError, TimeoutError, OSError) as e:
        logger.warning(f"Could not delete S3 files for KB '{kb.id}': {e}")

    await cleanup_kb_data(kb.name)
    logger.info(f"Deleted knowledge base '{id}'")
    return MessageResponse(message=f"Knowledge base '{id}' deleted successfully")
