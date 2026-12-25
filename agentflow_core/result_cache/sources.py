"""Tenant-scoped source reads for cached datasets and their tool calls."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

import sqlalchemy as sa

from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import CachedResult
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# How long a reader waits for the response outbox to apply a just-finished tool response.
OUTBOX_READY_WAIT_SECONDS = 1.5

logger = get_logger()

# The one declaration of the table is the ORM model; this module issues Core statements against it.
CACHED_RESULTS_TABLE = cast(sa.Table, CachedResult.__table__)

_NOT_EXPIRED = sa.or_(
    CACHED_RESULTS_TABLE.c.expires_at.is_(None),
    CACHED_RESULTS_TABLE.c.expires_at > sa.func.now(),
)


@dataclass(frozen=True)
class CachedResultSource:
    """A live cache row with the provenance of the tool call that produced it."""

    data: Any
    tool_name: str
    tool_call_id: str
    cached_at: datetime


def _scoped_predicate(conversation_id: str, cache_id: str | Sequence[str]) -> sa.ColumnElement[bool] | None:
    """Build the conversation + freshness predicate for a read.

    Rows live in the selected tenant database, which is the tenant: no row carries a tenant label.

    Returns ``None`` (caller treats as a miss) when no tenant is bound to the
    execution context: a read with no provable owner must never fall back to
    serving another tenant's row.
    """
    if get_tenant_id() is None:
        logger.error(
            "ResultCache read without tenant context; treating as cache miss",
            event="tool.result_cache.read_without_tenant",
            data={"cache_id": cache_id, "conversation_id": conversation_id},
        )
        return None
    return sa.and_(
        (
            CACHED_RESULTS_TABLE.c.id == cache_id
            if isinstance(cache_id, str)
            else CACHED_RESULTS_TABLE.c.id.in_(cache_id)
        ),
        CACHED_RESULTS_TABLE.c.conversation_id == conversation_id,
        _NOT_EXPIRED,
    )


async def get_sources(
    conversation_id: str, cache_ids: Sequence[str], *, session: AsyncSession | None = None
) -> dict[str, CachedResultSource]:
    """Read deduplicated live sources in one tenant/conversation-scoped query."""
    if not cache_ids:
        return {}
    predicate = _scoped_predicate(conversation_id, tuple(dict.fromkeys(cache_ids)))
    if predicate is None:
        return {}
    db = await get_database()
    async with session_scope(db, session) as scoped:
        rows = (
            await scoped.execute(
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
