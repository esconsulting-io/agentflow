"""
Conversation-scoped cache for large tool results, backed by PostgreSQL.

Stores full tool result data so only compact summaries need to live
in the LLM conversation history, saving context window space.
The middleware can later resolve a cache_id back to the items array
for inline artifact expansion.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.database.connection import get_database
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.result_cache.sources import CACHED_RESULTS_TABLE, CachedResultSource, _scoped_predicate
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()


class _ItemsNotTabular:
    """Sentinel: the cache row is present but exposes no single list to tabulate.

    Generic caching writes an empty ``items_key`` when a dict has zero or more
    than one list field, so its result is not expandable as a table even though
    the row is live. ``get_items`` returns this (not ``None``) for that case so
    callers can tell "row present, not tabular" apart from "row missing/expired".
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "ITEMS_NOT_TABULAR"


ITEMS_NOT_TABULAR = _ItemsNotTabular()


@dataclass(frozen=True)
class CachedResultRef:
    """Durable cache reference plus the metadata callers can safely show."""

    cache_id: str
    cached_at: datetime
    expires_at: datetime | None

    def as_summary_metadata(self) -> dict[str, str]:
        metadata = {"cached_at": self.cached_at.astimezone(timezone.utc).isoformat()}
        if self.expires_at is not None:
            metadata["expires_at"] = self.expires_at.astimezone(timezone.utc).isoformat()
        return metadata


class ResultCache:
    """Tenant- and conversation-scoped cache for large tool results, in PostgreSQL."""

    async def store_ref(
        self,
        conversation_id: str,
        encoded_data: str,
        *,
        tool_name: str,
        tool_call_id: str,
        items_key: str | None = None,
        ttl_seconds: int,
        session: AsyncSession | None = None,
    ) -> CachedResultRef | None:
        """Store an already-serialized result in Postgres, return cache ref metadata.

        ``encoded_data`` is the JSON the caller already produced, so the payload
        is serialized exactly once across the cache path. The text is cast
        to JSONB in SQL (PostgreSQL parses it server-side) instead of
        being handed back to SQLAlchemy as a dict, which would re-run
        ``json.dumps`` at bind time.

        Returns ``None`` (caller skips caching) when no tenant is bound to the
        execution context: cache references require an attributable execution
        owner as well as the selected tenant database.

        ``ttl_seconds`` is required: callers (``register_cached_tool`` /
        ``_REGISTRY``) all pick a deliberate TTL bucket (``TTL_CRM`` /
        ``TTL_COMMS`` / ``TTL_REALTIME`` / ``TTL_METADATA``). Values
        ``<= 0`` skip expiry entirely.

        ``tool_name`` / ``tool_call_id`` record provenance so a dataset can be
        resolved before the tool_response part (its durable source) is written.
        """
        if get_tenant_id() is None:
            logger.error(
                "ResultCache store without tenant context; skipping cache",
                event="tool.result_cache.store_without_tenant",
                data={"conversation_id": conversation_id},
            )
            return None
        cache_id = f"cr_{uuid.uuid4().hex[:12]}"
        cached_at = datetime.now(timezone.utc)
        expires_at = cached_at + timedelta(seconds=ttl_seconds) if ttl_seconds > 0 else None
        db = await get_database()
        async with write_scope(db, session) as scoped:
            await scoped.execute(
                sa.insert(CACHED_RESULTS_TABLE).values(
                    id=cache_id,
                    conversation_id=conversation_id,
                    data=sa.cast(sa.bindparam("data_json", encoded_data, type_=sa.Text()), JSONB),
                    items_key=items_key,
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    created_at=cached_at,
                    expires_at=expires_at,
                )
            )
        return CachedResultRef(cache_id=cache_id, cached_at=cached_at, expires_at=expires_at)

    async def get(self, conversation_id: str, cache_id: str, *, session: AsyncSession | None = None) -> dict | None:
        """Retrieve full cached result dict. Returns None if expired or missing."""
        predicate = _scoped_predicate(conversation_id, cache_id)
        if predicate is None:
            return None
        db = await get_database()
        async with session_scope(db, session) as scoped:
            result = await scoped.execute(sa.select(CACHED_RESULTS_TABLE.c.data).where(predicate))
            row = result.first()
        return row.data if row else None

    async def get_source(
        self, conversation_id: str, cache_id: str, *, session: AsyncSession | None = None
    ) -> CachedResultSource | None:
        """Return a live row with its producing tool call, or ``None`` when missing, expired or out of scope."""
        predicate = _scoped_predicate(conversation_id, cache_id)
        if predicate is None:
            return None
        db = await get_database()
        async with session_scope(db, session) as scoped:
            row = (
                await scoped.execute(
                    sa.select(
                        CACHED_RESULTS_TABLE.c.data,
                        CACHED_RESULTS_TABLE.c.tool_name,
                        CACHED_RESULTS_TABLE.c.tool_call_id,
                        CACHED_RESULTS_TABLE.c.created_at,
                    ).where(predicate, CACHED_RESULTS_TABLE.c.tool_call_id.isnot(None))
                )
            ).first()
        if row is None:
            return None
        return CachedResultSource(
            data=row.data, tool_name=row.tool_name, tool_call_id=row.tool_call_id, cached_at=row.created_at
        )

    async def get_items(
        self, conversation_id: str, cache_id: str, *, session: AsyncSession | None = None
    ) -> list[Any] | None | _ItemsNotTabular:
        """Retrieve the items array for artifact expansion.

        Returns the list on success, ``None`` when the row is missing or expired,
        and ``ITEMS_NOT_TABULAR`` when the row is live but resolves to no single
        list (e.g. a generic cache with an empty ``items_key``).
        """
        predicate = _scoped_predicate(conversation_id, cache_id)
        if predicate is None:
            return None
        db = await get_database()
        async with session_scope(db, session) as scoped:
            result = await scoped.execute(
                sa.select(CACHED_RESULTS_TABLE.c.data, CACHED_RESULTS_TABLE.c.items_key).where(predicate)
            )
            row = result.first()

        if not row:
            return None
        if not row.items_key:
            return ITEMS_NOT_TABULAR

        obj: Any = row.data
        for part in row.items_key.split("."):
            if isinstance(obj, dict):
                obj = obj.get(part)
            else:
                return ITEMS_NOT_TABULAR
        return obj if isinstance(obj, list) else ITEMS_NOT_TABULAR

    async def clear_conversation(
        self, conversation_id: str, *, tenant_id: str | None = None, session: AsyncSession | None = None
    ) -> None:
        """Delete this tenant's entries for a conversation.

        The selected tenant database holds only this tenant's rows. With no tenant context there is no provable
        owner, so skip; orphaned rows expire on their own TTL. Workers may pass their explicit database tenant
        without a request context.
        """
        if (get_tenant_id() if tenant_id is None else tenant_id) is None:
            logger.error(
                "ResultCache clear_conversation without tenant context; skipping",
                event="tool.result_cache.clear_without_tenant",
                data={"conversation_id": conversation_id},
            )
            return
        db = await get_database()
        async with write_scope(db, session) as scoped:
            await scoped.execute(
                sa.delete(CACHED_RESULTS_TABLE).where(CACHED_RESULTS_TABLE.c.conversation_id == conversation_id)
            )

    async def cleanup_expired(self, *, batch_size: int = 1000) -> int:
        """Delete expired entries in batches to avoid long-running locks.

        Deliberately tenant-agnostic: this is a time-only TTL sweep
        (``expires_at <= now()``) that exposes no payload, runs from a
        tenant-less maintenance context.
        """
        db = await get_database()
        total_deleted = 0
        while True:
            # Boundary: one transaction per batch keeps each delete's locks short.
            async with write_scope(db, None) as session:
                # Select a batch of expired cache_ids, then delete them
                expired_ids = (
                    (
                        await session.execute(
                            sa.select(CACHED_RESULTS_TABLE.c.id)
                            .where(
                                CACHED_RESULTS_TABLE.c.expires_at.isnot(None),
                                CACHED_RESULTS_TABLE.c.expires_at <= sa.func.now(),
                            )
                            .limit(batch_size)
                        )
                    )
                    .scalars()
                    .all()
                )
                if not expired_ids:
                    break
                await session.execute(
                    sa.delete(CACHED_RESULTS_TABLE).where(
                        CACHED_RESULTS_TABLE.c.id.in_(expired_ids),
                    )
                )
            total_deleted += len(expired_ids)
        if total_deleted:
            logger.info(f"Cleaned up {total_deleted} expired cached_results entries")
        return total_deleted


_cache = ResultCache()


def get_result_cache() -> ResultCache:
    return _cache
