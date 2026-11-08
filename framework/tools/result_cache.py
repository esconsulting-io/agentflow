"""
Conversation-scoped cache for large tool results, backed by PostgreSQL.

Stores full tool result data so only compact summaries need to live
in the LLM conversation history, saving context window space.
The middleware can later resolve a cache_id back to the items array
for inline artifact expansion.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from framework.context.tool_context import get_tenant_id
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

# Existing response-outbox apply window, shared by single and batched readers.
OUTBOX_READY_WAIT_SECONDS = 1.5

logger = get_logger()
MAX_RESULT_CACHE_BYTES = int(os.getenv("RESULT_CACHE_MAX_BYTES", str(2 * 1024 * 1024)))

CACHED_RESULTS_TABLE = sa.Table(
    "cached_results",
    sa.MetaData(),
    sa.Column("id", sa.String(20), primary_key=True),
    sa.Column("tenant_id", sa.String(255), nullable=True),
    sa.Column("conversation_id", sa.String(255), nullable=False),
    sa.Column("data", JSONB, nullable=False),
    sa.Column("items_key", sa.String(255), nullable=True),
    sa.Column("tool_name", sa.String(255), nullable=True),
    sa.Column("tool_call_id", sa.String(255), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
)

_NOT_EXPIRED = sa.or_(
    CACHED_RESULTS_TABLE.c.expires_at.is_(None),
    CACHED_RESULTS_TABLE.c.expires_at > sa.func.now(),
)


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
class CachedResultSource:
    """A live cache row with the provenance of the tool call that produced it."""

    data: Any
    tool_name: str
    tool_call_id: str
    cached_at: datetime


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


def _scoped_predicate(conversation_id: str, cache_id: str | Sequence[str]) -> sa.ColumnElement[bool] | None:
    """Build the tenant + conversation + freshness predicate for a read.

    ``cached_results`` is a single table shared across every tenant, so a
    cache_id resolution must be pinned to the caller's tenant — conversation
    scoping alone is insufficient for the CRM/email/Slack payloads it holds.

    Returns ``None`` (caller treats as a miss) when no tenant is bound to the
    execution context: a read with no provable owner must never fall back to
    serving another tenant's row.
    """
    tenant_id = get_tenant_id()
    if tenant_id is None:
        logger.error(
            "ResultCache read without tenant context; treating as cache miss",
            data={"cache_id": cache_id, "conversation_id": conversation_id},
        )
        return None
    return sa.and_(
        (
            CACHED_RESULTS_TABLE.c.id == cache_id
            if isinstance(cache_id, str)
            else CACHED_RESULTS_TABLE.c.id.in_(cache_id)
        ),
        CACHED_RESULTS_TABLE.c.tenant_id == tenant_id,
        CACHED_RESULTS_TABLE.c.conversation_id == conversation_id,
        _NOT_EXPIRED,
    )


class ResultCache:
    """Tenant- and conversation-scoped cache for large tool results, in PostgreSQL."""

    async def store_ref(
        self,
        conversation_id: str,
        encoded_data: str,
        encoded_byte_length: int,
        *,
        tool_name: str,
        tool_call_id: str,
        items_key: str | None = None,
        ttl_seconds: int,
    ) -> CachedResultRef | None:
        """Store an already-serialized result in Postgres, return cache ref metadata.

        ``encoded_data`` is the JSON the caller already produced and
        ``encoded_byte_length`` its UTF-8 size, so the payload is
        serialized exactly once across the cache path. The text is cast
        to JSONB in SQL (PostgreSQL parses it server-side) instead of
        being handed back to SQLAlchemy as a dict, which would re-run
        ``json.dumps`` at bind time.

        Returns ``None`` (caller skips caching) when no tenant is bound to the
        execution context: ``cached_results`` is shared across tenants, so a
        row written without a tenant could later be served cross-tenant.

        ``ttl_seconds`` is required: callers (``register_cached_tool`` /
        ``_REGISTRY``) all pick a deliberate TTL bucket (``TTL_CRM`` /
        ``TTL_COMMS`` / ``TTL_REALTIME`` / ``TTL_METADATA``). Values
        ``<= 0`` skip expiry entirely.

        ``tool_name`` / ``tool_call_id`` record provenance so a dataset can be
        resolved before the tool_response part (its durable source) is written.
        """
        tenant_id = get_tenant_id()
        if tenant_id is None:
            logger.error(
                "ResultCache store without tenant context; skipping cache",
                data={"conversation_id": conversation_id},
            )
            return None
        cache_id = f"cr_{uuid.uuid4().hex[:12]}"
        if encoded_byte_length > MAX_RESULT_CACHE_BYTES:
            raise ValueError(f"Cached tool result exceeds {MAX_RESULT_CACHE_BYTES} bytes")
        cached_at = datetime.now(timezone.utc)
        expires_at = cached_at + timedelta(seconds=ttl_seconds) if ttl_seconds > 0 else None
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.insert(CACHED_RESULTS_TABLE).values(
                    id=cache_id,
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    data=sa.cast(sa.bindparam("data_json", encoded_data, type_=sa.Text()), JSONB),
                    items_key=items_key,
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    created_at=cached_at,
                    expires_at=expires_at,
                )
            )
            await session.commit()
        return CachedResultRef(cache_id=cache_id, cached_at=cached_at, expires_at=expires_at)

    async def store(
        self,
        conversation_id: str,
        encoded_data: str,
        encoded_byte_length: int,
        *,
        tool_name: str,
        tool_call_id: str,
        items_key: str | None = None,
        ttl_seconds: int,
    ) -> str | None:
        """Store an already-serialized result in Postgres, return cache_id (``cr_<uuid12>``)."""
        cache_ref = await self.store_ref(
            conversation_id,
            encoded_data,
            encoded_byte_length,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            items_key=items_key,
            ttl_seconds=ttl_seconds,
        )
        return cache_ref.cache_id if cache_ref is not None else None

    async def get(self, conversation_id: str, cache_id: str) -> dict | None:
        """Retrieve full cached result dict. Returns None if expired or missing."""
        predicate = _scoped_predicate(conversation_id, cache_id)
        if predicate is None:
            return None
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(sa.select(CACHED_RESULTS_TABLE.c.data).where(predicate))
            row = result.first()
        return row.data if row else None

    async def get_source(self, conversation_id: str, cache_id: str) -> CachedResultSource | None:
        """Return a live row with its producing tool call, or ``None`` when missing, expired or out of scope."""
        predicate = _scoped_predicate(conversation_id, cache_id)
        if predicate is None:
            return None
        db = await get_database()
        async with db.async_session_factory() as session:
            row = (
                await session.execute(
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

    async def get_sources(self, conversation_id: str, cache_ids: Sequence[str]) -> dict[str, CachedResultSource]:
        """Read deduplicated live sources in one tenant/conversation-scoped query."""
        if not cache_ids:
            return {}
        predicate = _scoped_predicate(conversation_id, tuple(dict.fromkeys(cache_ids)))
        if predicate is None:
            return {}
        db = await get_database()
        async with db.async_session_factory() as session:
            rows = (
                await session.execute(
                    sa.select(
                        CACHED_RESULTS_TABLE.c.id,
                        CACHED_RESULTS_TABLE.c.data,
                        CACHED_RESULTS_TABLE.c.tool_name,
                        CACHED_RESULTS_TABLE.c.tool_call_id,
                        CACHED_RESULTS_TABLE.c.created_at,
                    ).where(predicate, CACHED_RESULTS_TABLE.c.tool_call_id.isnot(None))
                )
            ).all()
        return {
            row.id: CachedResultSource(
                data=row.data, tool_name=row.tool_name, tool_call_id=row.tool_call_id, cached_at=row.created_at
            )
            for row in rows
        }

    async def get_items(self, conversation_id: str, cache_id: str) -> list[Any] | None | _ItemsNotTabular:
        """Retrieve the items array for artifact expansion.

        Returns the list on success, ``None`` when the row is missing or expired,
        and ``ITEMS_NOT_TABULAR`` when the row is live but resolves to no single
        list (e.g. a generic cache with an empty ``items_key``).
        """
        predicate = _scoped_predicate(conversation_id, cache_id)
        if predicate is None:
            return None
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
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

    async def clear_conversation(self, conversation_id: str) -> None:
        """Delete this tenant's entries for a conversation.

        Scoped to the bound tenant so deleting a conversation can never reach
        across the shared table into another tenant's cached rows. With no
        tenant context there is no provable owner — skip rather than delete
        cross-tenant; orphaned rows expire on their own TTL.
        """
        tenant_id = get_tenant_id()
        if tenant_id is None:
            logger.error(
                "ResultCache clear_conversation without tenant context; skipping",
                data={"conversation_id": conversation_id},
            )
            return
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.delete(CACHED_RESULTS_TABLE).where(
                    CACHED_RESULTS_TABLE.c.tenant_id == tenant_id,
                    CACHED_RESULTS_TABLE.c.conversation_id == conversation_id,
                )
            )
            await session.commit()

    async def cleanup_expired(self, *, batch_size: int = 1000) -> int:
        """Delete expired entries in batches to avoid long-running locks.

        Deliberately tenant-agnostic: this is a time-only TTL sweep
        (``expires_at <= now()``) that exposes no payload, runs from a
        tenant-less maintenance context, and must still reap NULL-tenant
        orphan rows. The cross-tenant guard belongs on read/serve paths.
        """
        db = await get_database()
        total_deleted = 0
        while True:
            async with db.async_session_factory() as session:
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
                await session.commit()
            total_deleted += len(expired_ids)
        if total_deleted:
            logger.info(f"Cleaned up {total_deleted} expired cached_results entries")
        return total_deleted


_cache = ResultCache()


def get_result_cache() -> ResultCache:
    return _cache
