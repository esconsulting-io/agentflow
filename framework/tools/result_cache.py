"""
Conversation-scoped cache for large tool results, backed by PostgreSQL.

Stores full tool result data so only compact summaries need to live
in the LLM conversation history, saving context window space.
The middleware can later resolve a cache_id back to the items array
for inline artifact expansion.
"""

from datetime import datetime, timedelta, timezone
import os
from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()
MAX_RESULT_CACHE_BYTES = int(os.getenv("RESULT_CACHE_MAX_BYTES", str(2 * 1024 * 1024)))

CACHED_RESULTS_TABLE = sa.Table(
    "cached_results",
    sa.MetaData(),
    sa.Column("id", sa.String(20), primary_key=True),
    sa.Column("conversation_id", sa.String(255), nullable=False),
    sa.Column("data", JSONB, nullable=False),
    sa.Column("items_key", sa.String(255), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
)

_NOT_EXPIRED = sa.or_(
    CACHED_RESULTS_TABLE.c.expires_at.is_(None),
    CACHED_RESULTS_TABLE.c.expires_at > sa.func.now(),
)


class ResultCache:
    """Conversation-scoped cache for large tool results, stored in PostgreSQL."""

    async def store(
        self,
        conversation_id: str,
        encoded_data: str,
        encoded_byte_length: int,
        *,
        items_key: str | None = None,
        ttl_seconds: int,
    ) -> str:
        """Store an already-serialized result in Postgres, return cache_id (``cr_<uuid12>``).

        ``encoded_data`` is the JSON the caller already produced and
        ``encoded_byte_length`` its UTF-8 size, so the payload is
        serialized exactly once across the cache path. The text is cast
        to JSONB in SQL (PostgreSQL parses it server-side) instead of
        being handed back to SQLAlchemy as a dict, which would re-run
        ``json.dumps`` at bind time.

        ``ttl_seconds`` is required: callers (``register_cached_tool`` /
        ``_REGISTRY``) all pick a deliberate TTL bucket (``TTL_CRM`` /
        ``TTL_COMMS`` / ``TTL_REALTIME`` / ``TTL_METADATA``). Values
        ``<= 0`` skip expiry entirely.
        """
        cache_id = f"cr_{uuid.uuid4().hex[:12]}"
        if encoded_byte_length > MAX_RESULT_CACHE_BYTES:
            raise ValueError(f"Cached tool result exceeds {MAX_RESULT_CACHE_BYTES} bytes")
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds) if ttl_seconds > 0 else None
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.insert(CACHED_RESULTS_TABLE).values(
                    id=cache_id,
                    conversation_id=conversation_id,
                    data=sa.cast(sa.bindparam("data_json", encoded_data, type_=sa.Text()), JSONB),
                    items_key=items_key,
                    expires_at=expires_at,
                )
            )
            await session.commit()
        return cache_id

    async def get(self, conversation_id: str, cache_id: str) -> dict | None:
        """Retrieve full cached result dict. Returns None if expired or missing."""
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.select(CACHED_RESULTS_TABLE.c.data).where(
                    CACHED_RESULTS_TABLE.c.id == cache_id,
                    CACHED_RESULTS_TABLE.c.conversation_id == conversation_id,
                    _NOT_EXPIRED,
                )
            )
            row = result.first()
        return row.data if row else None

    async def get_items(self, conversation_id: str, cache_id: str) -> list[Any] | None:
        """Retrieve just the items array for artifact expansion. Returns None if expired."""
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.select(CACHED_RESULTS_TABLE.c.data, CACHED_RESULTS_TABLE.c.items_key).where(
                    CACHED_RESULTS_TABLE.c.id == cache_id,
                    CACHED_RESULTS_TABLE.c.conversation_id == conversation_id,
                    _NOT_EXPIRED,
                )
            )
            row = result.first()

        if not row or not row.items_key:
            return None

        obj: Any = row.data
        for part in row.items_key.split("."):
            if isinstance(obj, dict):
                obj = obj.get(part)
            else:
                return None
        return obj if isinstance(obj, list) else None

    async def clear_conversation(self, conversation_id: str) -> None:
        """Delete all entries for a conversation."""
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.delete(CACHED_RESULTS_TABLE).where(
                    CACHED_RESULTS_TABLE.c.conversation_id == conversation_id,
                )
            )
            await session.commit()

    async def cleanup_expired(self, *, batch_size: int = 1000) -> int:
        """Delete expired entries in batches to avoid long-running locks."""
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
