"""Bounded maintenance of expired scoped runtime sessions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, cast

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult

from agentflow_core.config.settings import RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import RuntimeSessionSnapshot
from agentflow_core.database.queue_claim import skip_locked_claim
from agentflow_core.utils.db_session import write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


RUNTIME_POLICY_RETENTION = timedelta(days=30)


class RuntimeScopePolicySnapshotService:
    """Retire expired snapshots and their unreferenced session generations."""

    async def cleanup_expired(
        self,
        *,
        tenant_name: str,
        now: datetime | None = None,
        limit: int | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        batch_limit = RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE if limit is None else limit
        if (
            not isinstance(batch_limit, int)
            or isinstance(batch_limit, bool)
            or not 1 <= batch_limit <= RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE
        ):
            raise ValueError(
                "Runtime scope policy snapshot cleanup limit must be between 1 and "
                f"{RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE}."
            )
        cutoff = (now or datetime.now(timezone.utc)) - RUNTIME_POLICY_RETENTION
        expired_ids = (
            sa.select(RuntimeSessionSnapshot.id)
            .where(RuntimeSessionSnapshot.expires_at < cutoff)
            .order_by(RuntimeSessionSnapshot.expires_at, RuntimeSessionSnapshot.id)
            .limit(batch_limit)
        )
        async with tenant_context(tenant_name):
            database = await get_database()
            async with write_scope(database, session) as session:
                result = await session.execute(
                    sa.delete(RuntimeSessionSnapshot)
                    .where(RuntimeSessionSnapshot.id.in_(expired_ids))
                    .execution_options(synchronize_session=False)
                )
                # Snapshots cascade FROM a family, so an emptied family outlives
                # its rows. Retire expired families with nothing left pointing at
                # them, bounded by the same batch limit.
                await session.execute(
                    skip_locked_claim(
                        """
                        DELETE FROM runtime_session_generations AS family
                        WHERE (family.principal_key, family.session_family) IN (
                            SELECT candidate.principal_key, candidate.session_family
                            FROM runtime_session_generations AS candidate
                            WHERE candidate.expires_at < :cutoff
                              AND NOT EXISTS (
                                  SELECT 1 FROM runtime_session_snapshots AS snapshot
                                  WHERE snapshot.principal_key = candidate.principal_key
                                    AND snapshot.session_family = candidate.session_family
                              )
                            ORDER BY candidate.expires_at
                            LIMIT :batch_limit
                            FOR UPDATE OF candidate SKIP LOCKED
                        )
                        """
                    ),
                    {"cutoff": cutoff, "batch_limit": batch_limit},
                )
        # AsyncSession.execute erases CursorResult for non-returning DML (SQLAlchemy stub gap).
        return int(cast(CursorResult[Any], result).rowcount or 0)
