"""
Conversation-scoped cache for large tool results, backed by PostgreSQL.

Stores full tool result data so only compact summaries need to live
in the LLM conversation history, saving context window space.
The middleware can later resolve a cache_id back to the items array
for inline artifact expansion.
"""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

CACHED_RESULTS_TABLE = sa.Table(
    "cached_results",
    sa.MetaData(),
    sa.Column("cache_id", sa.String(20), primary_key=True),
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
        data: dict,
        *,
        items_key: str | None = None,
        ttl_seconds: int | None = None,
    ) -> str:
        """Store result in Postgres, return cache_id (format: cr_<uuid12>)."""
        cache_id = f"cr_{uuid.uuid4().hex[:12]}"
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds) if ttl_seconds is not None else None
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.insert(CACHED_RESULTS_TABLE).values(
                    cache_id=cache_id,
                    conversation_id=conversation_id,
                    data=data,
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
                    CACHED_RESULTS_TABLE.c.cache_id == cache_id,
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
                    CACHED_RESULTS_TABLE.c.cache_id == cache_id,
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
                            sa.select(CACHED_RESULTS_TABLE.c.cache_id)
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
                        CACHED_RESULTS_TABLE.c.cache_id.in_(expired_ids),
                    )
                )
                await session.commit()
            total_deleted += len(expired_ids)
        if total_deleted:
            logger.info("Cleaned up %d expired cached_results entries", total_deleted)
        return total_deleted


_cache = ResultCache()


def get_result_cache() -> ResultCache:
    return _cache
