"""Database lookup helpers for knowledge bases.

All record→instance resolution goes through ``resolve_knowledge_base_record`` so the
tenant-scoped ``kb_registry`` cache is the single source of truth for live
``KnowledgeBase`` instances. Reusing the cached instance keeps its
initialized embedder — and the embedder's per-instance query-embedding LRU
— warm across chat turns instead of reconstructing a cold KB every turn.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator, Sequence
import uuid

import sqlalchemy as sa

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.database.migration_models import KnowledgeBaseModel
from framework.knowledge import kb_registry
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger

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


async def resolve_knowledge_base_record(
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


async def load_knowledge_base_for_runtime(
    kb_id: str,
    *,
    include_unavailable: bool = False,
) -> KnowledgeBase | None:
    """Load the KB with UUID ``kb_id`` with only the connection and search runtime initialized.

    ``kb_id`` must be a UUID; any other value raises ``ValueError``.
    """
    from framework.database.connection import get_database

    query = sa.select(KnowledgeBaseModel).where(
        KnowledgeBaseModel.id == uuid.UUID(kb_id),
        KnowledgeBaseModel.is_active.is_(True),
    )
    if not include_unavailable:
        query = query.where(KnowledgeBaseModel.available.is_(True))
    db = await get_database()
    async with db.async_session_factory() as session:
        record = (await session.execute(query)).scalar_one_or_none()

    if not record:
        return None

    return await resolve_knowledge_base_record(
        record,
        include_unavailable=include_unavailable,
        load_source=False,
    )


async def load_knowledge_base_without_initialization(
    kb_id: str, *, include_unavailable: bool = True, include_empty: bool = False
) -> KnowledgeBase | None:
    """Load the persisted metadata of the KB with UUID ``kb_id`` without registering or initializing its source.

    ``kb_id`` must be a UUID; any other value raises ``ValueError``.
    """
    return await KnowledgeBase.load_from_database(
        str(uuid.UUID(kb_id)),
        include_unavailable=include_unavailable,
        include_empty=include_empty,
        metadata_only=True,
    )


@dataclass(frozen=True, slots=True)
class KnowledgeBaseLoadFailure:
    """A readable KB row whose runtime could not be loaded; ``message`` is redacted."""

    kb_id: str
    kb_name: str
    error_type: str
    message: str


async def list_agent_knowledge_base_records(
    *,
    agent_id: str | None,
    kb_ids: Sequence[str] | None,
) -> list[KnowledgeBaseModel]:
    """Return active, available KB rows by exact UUID, in one query, ordered by id.

    ``agent_id`` limits the rows to the agent's active assignments; ``kb_ids``
    limits them to those UUIDs. At least one of the two is required.
    """
    from framework.database.connection import get_database
    from framework.database.migration_models import AgentKnowledgeBases

    if agent_id is None and kb_ids is None:
        raise ValueError("list_agent_knowledge_base_records requires agent_id or kb_ids")
    if kb_ids is not None and not kb_ids:
        return []
    query = sa.select(KnowledgeBaseModel).where(
        KnowledgeBaseModel.is_active.is_(True),
        KnowledgeBaseModel.available.is_(True),
    )
    if agent_id is not None:
        query = query.join(
            AgentKnowledgeBases,
            sa.and_(
                AgentKnowledgeBases.knowledge_base_id == KnowledgeBaseModel.id,
                AgentKnowledgeBases.agent_id == agent_id,
                AgentKnowledgeBases.is_active.is_(True),
            ),
        )
    if kb_ids is not None:
        query = query.where(KnowledgeBaseModel.id.in_([uuid.UUID(kb_id) for kb_id in kb_ids]))
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(query.order_by(KnowledgeBaseModel.id))
        return list(result.scalars().all())


async def resolve_knowledge_base_records(
    records: Sequence[KnowledgeBaseModel],
    *,
    include_unavailable: bool = False,
) -> tuple[list[KnowledgeBase], list[KnowledgeBaseLoadFailure]]:
    """Load the search runtime for each row; return the loaded KBs and the rows that failed, in row order."""
    from framework.security.redaction import redact_text

    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _resolve(record: KnowledgeBaseModel) -> KnowledgeBase | None:
        async with sem:
            return await resolve_knowledge_base_record(
                record,
                include_unavailable=include_unavailable,
                load_source=False,
            )

    results = await asyncio.gather(
        *(_resolve(record) for record in records),
        return_exceptions=True,
    )
    kbs: list[KnowledgeBase] = []
    failures: list[KnowledgeBaseLoadFailure] = []
    for record, result in zip(records, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            from framework.evals.knowledge import knowledge_cache_namespace

            if knowledge_cache_namespace() is not None:
                raise result
            failures.append(
                KnowledgeBaseLoadFailure(
                    kb_id=str(record.id),
                    kb_name=str(record.name),
                    error_type=type(result).__name__,
                    message=redact_text(str(result))[:500],
                )
            )
        elif result is not None:
            kbs.append(result)
    return kbs, failures
