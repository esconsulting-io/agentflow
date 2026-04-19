"""Helper functions for knowledge base endpoints."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from fastapi import HTTPException

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.services.access_control_service import verify_conversation_access
from framework.services.conversation_service import ConversationService

logger = get_logger()


async def resolve_history_for_rewrite(
    *,
    conversation_id: str | None,
    enable_query_rewrite: bool,
) -> list[dict[str, Any]] | None:
    """Fetch recent turns for conversation-aware KB query rewriting.

    Returns None when the caller didn't opt in (`enable_query_rewrite=False`
    or no `conversation_id`). When opted in, a missing/inaccessible
    conversation degrades silently to "no history" — the KB search itself
    shouldn't 404 because an optional enrichment can't find its context.
    """
    if not enable_query_rewrite or not conversation_id:
        return None
    if not await verify_conversation_access(conversation_id):
        logger.warning(
            f"Query rewrite requested against inaccessible conversation_id={conversation_id!r}; skipping rewrite"
        )
        return None
    return await ConversationService.recent_history_for_rewrite(conversation_id)


async def ensure_kb_initialized(kb: KnowledgeBase) -> None:
    """Initialize a KB's vector DB connection if not already initialized."""
    if not kb._initialized:
        try:
            await kb.initialize()
        except (RuntimeError, OSError) as e:
            logger.warning(f"Could not initialize KB '{kb.name}': {e}")


async def serialize_kb_summary(kb: KnowledgeBase) -> dict:
    """
    Produce a standard KB metadata dict with live stats for API list responses.

    Handles initialization, PGVector-aware file counting, and chunk counting.
    Callers can merge additional fields (e.g. ``agents``) onto the result.
    """
    await ensure_kb_initialized(kb)
    stats = await kb.get_stats()

    file_count = 0
    try:
        if kb.vector_db_type == "pgvector" and kb._initialized:
            documents = await kb.vector_db.list_documents()
            file_count = len(documents)
        else:
            file_count = len(kb.source_paths) if kb.source_paths else 0
    except (RuntimeError, OSError):
        file_count = len(kb.source_paths) if kb.source_paths else 0

    entry = kb.to_dict()
    entry.pop("defaults", None)
    entry.update(
        {
            "id": kb.id,
            "file_count": file_count,
            "chunk_count": stats["total_chunks"],
            "created_at": stats["created_at"],
            "updated_at": stats["updated_at"],
            "is_public": kb.is_public,
            "created_by_user_id": kb.created_by_user_id,
        }
    )
    return entry


async def get_kb_from_database(kb_id: str) -> KnowledgeBase:
    """Load a knowledge base by id or name. Raises 404 if missing."""
    import uuid as _uuid

    kb = None
    try:
        _uuid.UUID(kb_id)
    except ValueError:
        # Not a UUID — try resolving as a name.
        kb = await get_kb_by_name_from_database(kb_id)
    else:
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
                with contextlib.suppress(ValueError, AttributeError):
                    uuid_ids.append(_uuid.UUID(kid))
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
