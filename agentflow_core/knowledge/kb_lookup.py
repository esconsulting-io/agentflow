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
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, AsyncIterator, Sequence
import uuid

import sqlalchemy as sa

from agentflow_core.config.settings import DEFAULT_CONCURRENCY_LIMIT
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import KnowledgeBaseModel
from agentflow_core.database.proposed_assignments import assignment_text
from agentflow_core.knowledge import kb_registry
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data, redact_text
from agentflow_core.utils.async_tasks import await_cancellation_safe, bounded_gather
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.loop_local import LoopKeyed

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()


# A KB's gate lives only while a load holds or awaits it.
_load_gates: LoopKeyed[tuple[str, str], asyncio.Lock] = LoopKeyed(asyncio.Lock)


@asynccontextmanager
async def _single_flight_kb_load(kb_id: str) -> AsyncIterator[None]:
    """Serialize one KB's hydration without blocking other tenants or KBs."""
    async with _load_gates.get((kb_registry._tenant_key(), kb_id)):
        yield


async def resolve_knowledge_base_record(
    record: KnowledgeBaseModel,
    *,
    include_unavailable: bool = False,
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
    instance and forces a one-time reload+re-register. Resolution initializes
    the connection/search runtime only; it never indexes sources.

    Initialization failures propagate when the cached instance is not
    initialized. Returning that instance would let reads use a disconnected
    runtime.
    """
    kb_id = str(record.id)
    cached = kb_registry.get_by_id(kb_id)
    if cached is not None and not _is_stale(cached, record) and cached._initialized:
        return cached

    async with _single_flight_kb_load(kb_id):
        cached = kb_registry.get_by_id(kb_id)
        if cached is not None and not _is_stale(cached, record):
            if not cached._initialized:
                await cached.initialize()
            return cached

        kb = await KnowledgeBase.load_from_database(kb_id, include_unavailable=include_unavailable)
        if kb is None:
            if cached is not None:
                logger.warning(
                    f"KB {kb_id} is no longer available; evicting cached instance",
                    event="kb.lookup.evicted_unavailable",
                )
                await _evict_cached(cached)
            return None

        try:
            if cached is not None:
                await kb_registry.replace(cached, kb)
            else:
                await kb_registry.register(kb)
        except (asyncio.CancelledError, Exception):
            await _close_kb(kb)
            raise
        if cached is not None:
            await _close_kb(cached)
        return kb


async def _close_kb(kb: KnowledgeBase) -> None:
    try:
        await await_cancellation_safe(kb.close())
    except Exception as e:  # noqa: BLE001 — cleanup must not mask lookup fallback/replacement
        logger.warning(
            "Failed to close KB",
            event="kb.lookup.close_failed",
            data={"kb_id": kb.id, "kb_name": kb.name, **exception_log_data(e)},
            exc_info=True,
        )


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
    session: AsyncSession | None = None,
) -> KnowledgeBase | None:
    """Load the KB with UUID ``kb_id`` with only the connection and search runtime initialized.

    ``kb_id`` must be a UUID; any other value raises ``ValueError``.
    """

    query = sa.select(KnowledgeBaseModel).where(
        KnowledgeBaseModel.id == uuid.UUID(kb_id),
        KnowledgeBaseModel.live(),
    )
    if not include_unavailable:
        query = query.where(KnowledgeBaseModel.available.is_(True))
    db = await get_database()
    async with session_scope(db, session) as scoped:
        record = (await scoped.execute(query)).scalar_one_or_none()

    if not record:
        return None

    return await resolve_knowledge_base_record(record, include_unavailable=include_unavailable)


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
    session: AsyncSession | None = None,
) -> list[KnowledgeBaseModel]:
    """Return active, available KB rows by exact UUID, in one query, ordered by id.

    ``agent_id`` limits the rows to the agent's active assignments; ``kb_ids``
    limits them to those UUIDs. At least one of the two is required.
    """

    if agent_id is None and kb_ids is None:
        raise ValueError("list_agent_knowledge_base_records requires agent_id or kb_ids")
    if kb_ids is not None and not kb_ids:
        return []
    query = sa.select(KnowledgeBaseModel).where(
        KnowledgeBaseModel.live(),
        KnowledgeBaseModel.available.is_(True),
    )
    if agent_id is not None:
        assigned = (
            assignment_text(
                "SELECT knowledge_base_id FROM agent_knowledge_bases WHERE agent_id = :agent_id AND archived_at IS NULL"
            )
            .bindparams(agent_id=agent_id)
            .columns(knowledge_base_id=sa.Uuid)
            .subquery()
        )
        query = query.where(KnowledgeBaseModel.id.in_(sa.select(assigned.c.knowledge_base_id)))
    if kb_ids is not None:
        query = query.where(KnowledgeBaseModel.id.in_([uuid.UUID(kb_id) for kb_id in kb_ids]))
    db = await get_database()
    async with session_scope(db, session) as scoped:
        result = await scoped.execute(query.order_by(KnowledgeBaseModel.id))
        return list(result.scalars().all())


async def resolve_knowledge_base_records(
    records: Sequence[KnowledgeBaseModel],
    *,
    include_unavailable: bool = False,
) -> tuple[list[KnowledgeBase], list[KnowledgeBaseLoadFailure]]:
    """Load the search runtime for each row; return the loaded KBs and the rows that failed, in row order."""

    async def _resolve(record: KnowledgeBaseModel) -> KnowledgeBase | None:
        return await resolve_knowledge_base_record(record, include_unavailable=include_unavailable)

    results = await bounded_gather(
        *(_resolve(record) for record in records),
        max_concurrent=DEFAULT_CONCURRENCY_LIMIT,
        return_exceptions=True,
    )
    kbs: list[KnowledgeBase] = []
    failures: list[KnowledgeBaseLoadFailure] = []
    for record, result in zip(records, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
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
