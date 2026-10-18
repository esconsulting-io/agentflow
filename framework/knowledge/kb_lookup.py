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
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator

import sqlalchemy as sa

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.database.migration_models import KnowledgeBaseModel
from framework.knowledge import kb_registry
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.plugins.contracts import ScopeRef

logger = get_logger()


@dataclass
class _LoadGate:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


_load_gates: dict[tuple[str, str], _LoadGate] = {}


@asynccontextmanager
async def _single_flight_kb_load(kb_id: str) -> AsyncIterator[None]:
    """Serialize one KB's hydration without blocking other tenants or KBs."""
    key = (kb_registry._tenant_key(), kb_id)
    gate = _load_gates.setdefault(key, _LoadGate())
    gate.users += 1
    try:
        async with gate.lock:
            yield
    finally:
        gate.users -= 1
        if gate.users == 0 and _load_gates.get(key) is gate:
            _load_gates.pop(key, None)


def _runtime_is_ready(kb: KnowledgeBase, *, load_source: bool) -> bool:
    if not kb._initialized:
        return False
    return not (load_source and kb.source_paths and not kb._source_loaded)


async def _resolve_record(
    record: KnowledgeBaseModel,
    *,
    include_unavailable: bool = False,
    load_source: bool,
) -> KnowledgeBase | None:
    """Return a live ``KnowledgeBase`` for ``record``, reusing the registry.

    Availability is enforced by the callers' row queries (``available IS
    TRUE`` unless ``include_unavailable``), so every record passed here is
    already readable for the requested mode; disabling a KB bumps its
    DB-managed ``updated_at``, which makes any cached instance stale and
    forces the reload path below to evict or replace it.

    Cache hit only counts when the cached instance is not older than the
    row's ``updated_at`` (DB-managed ``onupdate``), so any KB config change
    — description, chunking, source, enrichment — invalidates the stale
    instance and forces a one-time reload+re-register. Runtime-only callers
    initialize the connection/search surface without loading sources; explicit
    source-loading callers promote the cached instance when necessary.

    Initialization failures propagate when the cached instance is not ready for
    the requested mode. Returning that instance would let reads use a disconnected
    runtime or let mutations proceed before their required source load completed.
    """
    kb_id = str(record.id)
    from framework.evals.knowledge import knowledge_base_is_selected, resolve_knowledge_source

    if not knowledge_base_is_selected(kb_id):
        return None
    source = await resolve_knowledge_source(kb_id)
    cached = kb_registry.get_by_id(kb_id)
    if cached is not None and source is not None and cached._eval_source != source:
        raise ValueError("eval knowledge source changed inside its generation")
    if cached is not None and not _is_stale(cached, record) and _runtime_is_ready(cached, load_source=load_source):
        return cached

    async with _single_flight_kb_load(kb_id):
        cached = kb_registry.get_by_id(kb_id)
        if cached is not None and source is not None and cached._eval_source != source:
            raise ValueError("eval knowledge source changed inside its generation")
        if cached is not None and not _is_stale(cached, record):
            if not _runtime_is_ready(cached, load_source=load_source):
                await cached.initialize(load_source=load_source)
            return cached

        try:
            if source is None:
                kb = await KnowledgeBase.load_from_database(kb_id, include_unavailable=include_unavailable)
            else:
                kb = await KnowledgeBase.load_from_database(
                    kb_id, include_unavailable=include_unavailable, eval_source=source
                )
        except Exception as e:  # noqa: BLE001 — keep serving the old instance on refresh failures
            if source is not None:
                raise
            if cached is not None and _runtime_is_ready(cached, load_source=load_source):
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
                if load_source:
                    await kb_registry.replace(cached, kb)
                else:
                    await kb_registry.replace_runtime(cached, kb)
            except Exception as e:  # noqa: BLE001 — preserve the still-serving cached instance if refresh init fails
                await _close_kb(kb)
                if source is not None:
                    raise
                if _runtime_is_ready(cached, load_source=load_source):
                    logger.warning(f"Failed to initialize refreshed KB {kb_id}; using cached instance: {e}")
                    return cached
                raise
            await _close_kb(cached)
            return kb

        if load_source:
            await kb_registry.register(kb)
        else:
            await kb_registry.register_runtime(kb)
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
    """Load a knowledge base by UUID or name and initialize its configured sources."""
    return await _load_knowledge_base(
        kb_id,
        include_unavailable=include_unavailable,
        load_source=True,
    )


async def load_knowledge_base_for_runtime(
    kb_id: str,
    *,
    include_unavailable: bool = False,
) -> KnowledgeBase | None:
    """Load a KB with only the connection and search runtime initialized."""
    return await _load_knowledge_base(
        kb_id,
        include_unavailable=include_unavailable,
        load_source=False,
    )


async def _load_knowledge_base(
    kb_id: str,
    *,
    include_unavailable: bool,
    load_source: bool,
) -> KnowledgeBase | None:
    import uuid as _uuid

    try:
        _uuid.UUID(kb_id)
    except ValueError:
        return await _load_knowledge_base_by_name(
            kb_id,
            include_unavailable=include_unavailable,
            load_source=load_source,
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
        load_source=load_source,
    )


async def load_knowledge_base_without_initialization(
    kb_id: str, *, include_unavailable: bool = True, include_empty: bool = False
) -> KnowledgeBase | None:
    """Load persisted KB metadata without registering or initializing its source."""
    import uuid as _uuid

    try:
        _uuid.UUID(kb_id)
    except ValueError:
        return await KnowledgeBase.load_from_database_by_name(
            kb_id,
            include_unavailable=include_unavailable,
            include_empty=include_empty,
            metadata_only=True,
        )
    return await KnowledgeBase.load_from_database(
        kb_id,
        include_unavailable=include_unavailable,
        include_empty=include_empty,
        metadata_only=True,
    )


async def load_provisional_knowledge_base_without_initialization(kb_id: str) -> KnowledgeBase | None:
    """Load one unpublished KB for lifecycle recovery without source I/O."""
    return await KnowledgeBase.load_from_database(
        kb_id,
        include_unavailable=True,
        include_inactive=True,
    )


async def load_knowledge_base_by_name(
    name: str,
    *,
    include_unavailable: bool = False,
    owner_scope: ScopeRef | None = None,
) -> KnowledgeBase | None:
    """Load one unambiguous KB name within its immutable owner boundary."""
    return await _load_knowledge_base_by_name(
        name,
        include_unavailable=include_unavailable,
        load_source=True,
        owner_scope=owner_scope,
    )


async def _load_knowledge_base_by_name(
    name: str,
    *,
    include_unavailable: bool,
    load_source: bool,
    owner_scope: ScopeRef | None = None,
) -> KnowledgeBase | None:
    from framework.database.connection import get_database

    db = await get_database()
    async with db.async_session_factory() as session:
        query = sa.select(KnowledgeBaseModel).where(
            KnowledgeBaseModel.name == name,
            KnowledgeBaseModel.is_active.is_(True),
        )
        if owner_scope is None:
            query = query.where(
                KnowledgeBaseModel.owner_provider.is_(None),
                KnowledgeBaseModel.owner_scope_type.is_(None),
                KnowledgeBaseModel.owner_scope_id.is_(None),
            )
        else:
            query = query.where(
                KnowledgeBaseModel.owner_provider == owner_scope.provider,
                KnowledgeBaseModel.owner_scope_type == owner_scope.scope_type,
                KnowledgeBaseModel.owner_scope_id == owner_scope.scope_id,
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
        load_source=load_source,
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
                load_source=False,
            )

    results = await asyncio.gather(
        *(_resolve(record) for record in kb_records),
        return_exceptions=True,
    )
    kbs = []
    for record, result in zip(kb_records, results, strict=True):
        if isinstance(result, Exception):
            from framework.evals.knowledge import knowledge_cache_namespace

            if knowledge_cache_namespace() is not None:
                raise result
            logger.warning(f"Failed to load KB {record.id} ({record.name}): {result}")
        elif result:
            kbs.append(result)

    return kbs
