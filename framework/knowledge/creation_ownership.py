"""Exact creation-worker ownership at provisional source and index writes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from framework.batch.job_store import BatchJobOwnership


class CreationConflictError(RuntimeError):
    """A version, state, name reservation, or idempotency contract conflicted."""


@dataclass(frozen=True)
class CreationWorkerOwnership:
    operation_id: UUID
    attempt_id: UUID
    tenant_id: str
    lease_token: str
    job: BatchJobOwnership


async def lock_creation_worker_in_session(
    session: AsyncSession,
    ownership: CreationWorkerOwnership,
    *,
    kb_id: UUID,
    stage: Literal["processing", "publishing"] = "processing",
) -> None:
    """Lock the job, operation and attempt before locking a provisional KB."""
    admitted = await session.scalar(
        sa.text(
            """
            SELECT o.id FROM batch_jobs j
            JOIN kb_creation_operations o ON o.id = :operation_id
            JOIN kb_creation_attempts a ON a.operation_id = o.id AND a.id = :attempt_id
            WHERE j.id = :job_id AND j.status = 'processing' AND j.claim_token = :claim_token
              AND j.metadata->>'operation' = 'kb_create'
              AND j.metadata->'config'->>'operation_id' = CAST(o.id AS text)
              AND o.tenant_id = :tenant_id AND o.target_kb_id = :kb_id AND o.status = :stage
              AND o.terminal_intent IS DISTINCT FROM 'cancelled'
              AND a.status = :stage AND a.cancel_requested_at IS NULL
              AND a.lease_token = :lease_token AND a.lease_expires_at > CURRENT_TIMESTAMP
            FOR UPDATE OF j, o, a
            """
        ),
        {
            "operation_id": ownership.operation_id,
            "attempt_id": ownership.attempt_id,
            "job_id": ownership.job.job_id,
            "claim_token": ownership.job.token,
            "tenant_id": ownership.tenant_id,
            "kb_id": kb_id,
            "lease_token": ownership.lease_token,
            "stage": stage,
        },
    )
    if admitted is None:
        raise CreationConflictError("Creation worker no longer owns this provisional knowledge base")


async def lock_creation_worker_on_connection(conn: Any, ownership: CreationWorkerOwnership, *, kb_id: str) -> None:
    """Apply the same publication fence inside the vector writer's transaction."""
    admitted = await conn.fetchval(
        """
        SELECT o.id FROM batch_jobs j
        JOIN kb_creation_operations o ON o.id = $1
        JOIN kb_creation_attempts a ON a.operation_id = o.id AND a.id = $2
        WHERE j.id = $3 AND j.status = 'processing' AND j.claim_token = $4
          AND j.metadata->>'operation' = 'kb_create'
          AND j.metadata->'config'->>'operation_id' = CAST(o.id AS text)
          AND o.tenant_id = $5 AND o.target_kb_id = $6 AND o.status = 'processing'
          AND o.terminal_intent IS DISTINCT FROM 'cancelled'
          AND a.status = 'processing' AND a.cancel_requested_at IS NULL
          AND a.lease_token = $7 AND a.lease_expires_at > CURRENT_TIMESTAMP
        FOR UPDATE OF j, o, a
        """,
        ownership.operation_id,
        ownership.attempt_id,
        ownership.job.job_id,
        ownership.job.token,
        ownership.tenant_id,
        UUID(kb_id),
        ownership.lease_token,
    )
    if admitted is None:
        raise CreationConflictError("Creation worker no longer owns this provisional knowledge base")
