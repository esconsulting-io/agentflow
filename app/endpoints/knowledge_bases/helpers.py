"""Helper functions for knowledge base endpoints."""

from fastapi import HTTPException
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


async def get_kb_from_database(kb_id: str) -> KnowledgeBase:
    """
    Load a knowledge base from the database.
    
    Args:
        kb_id: Knowledge base ID
        
    Returns:
        KnowledgeBase instance
        
    Raises:
        HTTPException: If KB not found (404)
    """
    kb = await KnowledgeBase.load_from_database(kb_id)
    if not kb:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    return kb


async def get_kb_by_name_from_database(name: str) -> KnowledgeBase | None:
    """
    Load a knowledge base by name from the database.
    
    Args:
        name: Knowledge base name
        
    Returns:
        KnowledgeBase instance or None if not found
    """
    from framework.database.connection import get_database
    from framework.database.migration_models import KnowledgeBaseModel
    import sqlalchemy as sa
    
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.name == name)
        )
        record = result.scalar_one_or_none()
        
    if not record:
        return None
        
    return await KnowledgeBase.load_from_database(record.id)


async def list_kbs_from_database(tenant_id: str | None = None, limit: int = 100) -> list[KnowledgeBase]:
    """
    List all knowledge bases from the database.
    
    Args:
        tenant_id: Optional tenant ID for filtering (returns public + tenant-owned KBs)
        limit: Maximum number of KBs to return
        
    Returns:
        List of KnowledgeBase instances
    """
    from framework.database.connection import get_database
    from framework.database.migration_models import KnowledgeBaseModel
    import sqlalchemy as sa
    
    db = await get_database()
    async with db.async_session_factory() as session:
        if tenant_id:
            query = sa.select(KnowledgeBaseModel).where(
                sa.or_(
                    KnowledgeBaseModel.is_public == True,
                    KnowledgeBaseModel.tenant_id == tenant_id
                )
            ).limit(limit)
        else:
            query = sa.select(KnowledgeBaseModel).limit(limit)
            
        result = await session.execute(query)
        kb_records = result.scalars().all()
    
    # Load each KB from database
    kbs = []
    for record in kb_records:
        try:
            kb = await KnowledgeBase.load_from_database(record.id)
            if kb:
                kbs.append(kb)
        except Exception as e:
            logger.warning(f"Failed to load KB {record.id} ({record.name}): {e}")
            continue
    
    return kbs

