"""Schedule archival memory re-embedding without initializing the embedding client."""

from __future__ import annotations

from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.batch.job_store import create_job_in_session
from agentflow_core.job_admission import JobMetadata

MEMORY_REEMBED_OPERATION = "memory_reembed"


async def enqueue_memory_reembed_in_session(session: AsyncSession, *, tenant_id: str) -> str:
    """Queue one re-embed job in the caller's transaction unless one is already queued; return the queued job id."""
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": f"{tenant_id}:{MEMORY_REEMBED_OPERATION}"},
    )
    queued = (
        await session.execute(
            sa.text(
                """
                SELECT id
                FROM batch_jobs
                WHERE operation = :operation
                  AND status = 'queued'
                ORDER BY created_at, id
                LIMIT 1
                """
            ),
            {"operation": MEMORY_REEMBED_OPERATION},
        )
    ).scalar_one_or_none()
    if queued is not None:
        return str(queued)
    job_id = f"{MEMORY_REEMBED_OPERATION}_{uuid4().hex}"
    await create_job_in_session(
        session,
        job_id=job_id,
        user_id=None,
        items=[{}],
        metadata=JobMetadata(
            operation=MEMORY_REEMBED_OPERATION,
            idempotency_key=job_id,
        ),
    )
    return job_id
