"""Helper functions for knowledge base endpoints."""

import asyncio

from fastapi import HTTPException

from config.settings import DEFAULT_CONCURRENCY_LIMIT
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
    import sqlalchemy as sa

    from framework.database.connection import get_database
    from framework.database.migration_models import KnowledgeBaseModel

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.name == name))
        record = result.scalar_one_or_none()

    if not record:
        return None

    return await KnowledgeBase.load_from_database(record.id)


async def list_kbs_from_database(
    limit: int = 100,
    kb_ids: list[str] | None = None,
) -> list[KnowledgeBase]:
    """
    List knowledge bases from the database, optionally filtered by IDs.

    Args:
        limit: Maximum number of KBs to return
        kb_ids: If provided, only load KBs with these IDs or names
    """
    import sqlalchemy as sa

    from framework.database.connection import get_database
    from framework.database.migration_models import KnowledgeBaseModel

    db = await get_database()
    async with db.async_session_factory() as session:
        query = sa.select(KnowledgeBaseModel)
        if kb_ids:
            import uuid as _uuid

            uuid_ids = []
            for kid in kb_ids:
                try:
                    uuid_ids.append(_uuid.UUID(kid))
                except (ValueError, AttributeError):
                    pass
            clauses = [KnowledgeBaseModel.name.in_(kb_ids)]
            if uuid_ids:
                clauses.append(KnowledgeBaseModel.id.in_(uuid_ids))
            query = query.where(sa.or_(*clauses))
        query = query.limit(limit)
        result = await session.execute(query)
        kb_records = result.scalars().all()

    # Load KBs concurrently (bounded to avoid exhausting the DB pool)
    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _load(record_id: str) -> KnowledgeBase | None:
        async with sem:
            return await KnowledgeBase.load_from_database(record_id)

    results = await asyncio.gather(
        *(_load(record.id) for record in kb_records),
        return_exceptions=True,
    )
    kbs = []
    for record, result in zip(kb_records, results, strict=True):
        if isinstance(result, Exception):
            logger.warning(f"Failed to load KB {record.id} ({record.name}): {result}")
        elif result:
            kbs.append(result)

    return kbs
