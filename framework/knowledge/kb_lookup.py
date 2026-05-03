"""Database lookup helpers for knowledge bases."""

from __future__ import annotations

import asyncio
import contextlib

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


async def load_knowledge_base(kb_id: str) -> KnowledgeBase | None:
    """Load a knowledge base by UUID or name."""
    import uuid as _uuid

    try:
        _uuid.UUID(kb_id)
    except ValueError:
        return await load_knowledge_base_by_name(kb_id)
    return await KnowledgeBase.load_from_database(kb_id)


async def load_knowledge_base_by_name(name: str) -> KnowledgeBase | None:
    """Load a knowledge base by name."""
    import sqlalchemy as sa

    from framework.database.connection import get_database
    from framework.database.migration_models import KnowledgeBaseModel

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.select(KnowledgeBaseModel).where(
                KnowledgeBaseModel.name == name,
                KnowledgeBaseModel.is_active.is_(True),
            )
        )
        record = result.scalar_one_or_none()

    if not record:
        return None

    return await KnowledgeBase.load_from_database(record.id)


async def list_knowledge_bases(
    *,
    limit: int = 100,
    kb_ids: list[str] | None = None,
) -> list[KnowledgeBase]:
    """List knowledge bases from the database, optionally filtered by UUID or name."""
    import uuid as _uuid

    import sqlalchemy as sa

    from framework.database.connection import get_database
    from framework.database.migration_models import KnowledgeBaseModel

    db = await get_database()
    async with db.async_session_factory() as session:
        query = sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.is_active.is_(True))
        if kb_ids:
            uuid_ids = []
            for kid in kb_ids:
                with contextlib.suppress(ValueError, AttributeError):
                    uuid_ids.append(_uuid.UUID(kid))
            clauses = [KnowledgeBaseModel.name.in_(kb_ids)]
            if uuid_ids:
                clauses.append(KnowledgeBaseModel.id.in_(uuid_ids))
            query = query.where(sa.or_(*clauses))
        query = query.limit(limit)
        result = await session.execute(query)
        kb_records = result.scalars().all()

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
