"""Database lookup helpers for knowledge bases.

All record→instance resolution goes through ``_resolve_record`` so the
tenant-scoped ``kb_registry`` cache is the single source of truth for live
``KnowledgeBase`` instances. Reusing the cached instance keeps its
initialized embedder — and the embedder's per-instance query-embedding LRU
— warm across chat turns instead of reconstructing a cold KB every turn.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone

import sqlalchemy as sa

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.database.migration_models import KnowledgeBaseModel
from framework.knowledge import kb_registry
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


async def _resolve_record(
    record: KnowledgeBaseModel,
    *,
    include_unavailable: bool = False,
) -> KnowledgeBase | None:
    """Return a live ``KnowledgeBase`` for ``record``, reusing the registry.

    Cache hit only counts when the cached instance is not older than the
    row's ``updated_at`` (DB-managed ``onupdate``), so any KB config change
    — description, chunking, source, enrichment — invalidates the stale
    instance and forces a one-time reload+re-register. ``register`` runs
    ``initialize()`` once; subsequent turns reuse the warm instance and its
    query-embedding cache.
    """
    kb_id = str(record.id)
    cached = kb_registry.get_by_id(kb_id)
    if cached is not None and not _is_stale(cached, record):
        if not include_unavailable and not await _is_currently_available(kb_id):
            await _evict_cached(cached)
            return None
        return cached

    try:
        kb = await KnowledgeBase.load_from_database(
            kb_id,
            include_unavailable=include_unavailable,
        )
    except Exception as e:  # noqa: BLE001 — keep serving the old instance on refresh failures
        if cached is not None:
            logger.warning(f"Failed to refresh stale KB {kb_id}; using cached instance: {e}")
            return cached
        raise
    if kb is None:
        if cached is not None:
            logger.warning(f"KB {kb_id} is no longer available; evicting cached instance")
            await _evict_cached(cached)
        return None

    if cached is not None:
        try:
            await kb_registry.replace(cached, kb)
        except Exception as e:  # noqa: BLE001 — preserve the still-serving cached instance if refresh init fails
            logger.warning(f"Failed to initialize refreshed KB {kb_id}; using cached instance: {e}")
            await _close_kb(kb)
            return cached
        await _close_kb(cached)
        return kb

    await kb_registry.register(kb)
    return kb


async def _close_kb(kb: KnowledgeBase) -> None:
    try:
        await kb.close()
    except Exception as e:  # noqa: BLE001 — cleanup must not mask lookup fallback/replacement
        logger.warning(f"Failed to close KB {kb.id} ({kb.name}): {e}")


async def _evict_cached(kb: KnowledgeBase) -> None:
    removed = kb_registry.unregister_if_current(kb)
    if removed is not None:
        await _close_kb(removed)


async def _is_currently_available(kb_id: str) -> bool:
    """Re-check availability before returning a warm cached instance."""
    from framework.database.connection import get_database

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.select(KnowledgeBaseModel.available).where(
                KnowledgeBaseModel.id == kb_id,
                KnowledgeBaseModel.is_active.is_(True),
            )
        )
        available = result.scalar_one_or_none()
    return bool(available)


def _as_utc_aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _is_stale(cached: KnowledgeBase, record: KnowledgeBaseModel) -> bool:
    """True when the row was updated after the cached instance was loaded.

    Both timestamps come from the same ``updated_at`` column, so a missing
    value on either side means we can't prove freshness — treat as stale and
    reload rather than serve a possibly-outdated instance.
    """
    cached_updated_at = _as_utc_aware(getattr(cached, "updated_at", None))
    record_updated_at = _as_utc_aware(record.updated_at)
    if cached_updated_at is None or record_updated_at is None:
        return True
    return record_updated_at > cached_updated_at


async def load_knowledge_base(
    kb_id: str,
    *,
    include_unavailable: bool = False,
) -> KnowledgeBase | None:
    """Load a knowledge base by UUID or name."""
    import uuid as _uuid

    try:
        _uuid.UUID(kb_id)
    except ValueError:
        return await load_knowledge_base_by_name(
            kb_id,
            include_unavailable=include_unavailable,
        )

    from framework.database.connection import get_database

    db = await get_database()
    async with db.async_session_factory() as session:
        query = sa.select(KnowledgeBaseModel).where(
            KnowledgeBaseModel.id == kb_id,
            KnowledgeBaseModel.is_active.is_(True),
        )
        if not include_unavailable:
            query = query.where(KnowledgeBaseModel.available.is_(True))
        result = await session.execute(query)
        record = result.scalar_one_or_none()

    if not record:
        return None

    return await _resolve_record(
        record,
        include_unavailable=include_unavailable,
    )


async def load_knowledge_base_without_initialization(kb_id: str) -> KnowledgeBase | None:
    """Load persisted KB metadata without registering or initializing its source."""
    import uuid as _uuid

    try:
        _uuid.UUID(kb_id)
    except ValueError:
        return await KnowledgeBase.load_from_database_by_name(
            kb_id,
            include_unavailable=True,
        )
    return await KnowledgeBase.load_from_database(
        kb_id,
        include_unavailable=True,
    )


async def load_knowledge_base_by_name(
    name: str,
    *,
    include_unavailable: bool = False,
) -> KnowledgeBase | None:
    """Load a knowledge base by name."""
    from framework.database.connection import get_database

    db = await get_database()
    async with db.async_session_factory() as session:
        query = sa.select(KnowledgeBaseModel).where(
            KnowledgeBaseModel.name == name,
            KnowledgeBaseModel.is_active.is_(True),
        )
        if not include_unavailable:
            query = query.where(KnowledgeBaseModel.available.is_(True))
        result = await session.execute(query)
        record = result.scalar_one_or_none()

    if not record:
        return None

    return await _resolve_record(
        record,
        include_unavailable=include_unavailable,
    )


async def list_knowledge_bases(
    *,
    limit: int = 100,
    kb_ids: list[str] | None = None,
    include_unavailable: bool = False,
) -> list[KnowledgeBase]:
    """List knowledge bases from the database, optionally filtered by UUID or name."""
    import uuid as _uuid

    from framework.database.connection import get_database

    db = await get_database()
    async with db.async_session_factory() as session:
        query = sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.is_active.is_(True))
        if not include_unavailable:
            query = query.where(KnowledgeBaseModel.available.is_(True))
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

    async def _resolve(record: KnowledgeBaseModel) -> KnowledgeBase | None:
        async with sem:
            return await _resolve_record(
                record,
                include_unavailable=include_unavailable,
            )

    results = await asyncio.gather(
        *(_resolve(record) for record in kb_records),
        return_exceptions=True,
    )
    kbs = []
    for record, result in zip(kb_records, results, strict=True):
        if isinstance(result, Exception):
            logger.warning(f"Failed to load KB {record.id} ({record.name}): {result}")
        elif result:
            kbs.append(result)

    return kbs
