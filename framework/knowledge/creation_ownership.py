"""Exact creation-worker ownership at provisional source and index writes."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import KB_CREATION_STALE_SECONDS
from framework.database.connection import get_async_session
from framework.database.migration_models import KBCreationResourceLedgerModel
from framework.utils.async_tasks import await_cancellation_safe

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


@dataclass(frozen=True)
class GeneratedResourceLease:
    operation_id: UUID
    resource_key: str
    token: str


async def claim_generated_resources_in_session(
    session: AsyncSession, *, operation_id: UUID, attempt_id: UUID, kb_id: UUID, cleanup: bool = False
) -> GeneratedResourceLease | None:
    """Claim one prefix in the existing ledger while its operation is locked."""
    now = datetime.now(timezone.utc)
    lease = GeneratedResourceLease(operation_id, f"knowledge_bases/{kb_id}/", uuid4().hex)
    values = {
        "operation_id": operation_id,
        "attempt_id": attempt_id,
        "resource_type": "storage_prefix",
        "resource_key": lease.resource_key,
        "ownership": "generated",
        "status": "cleanup_pending" if cleanup else "uploading",
        "upload_lease_token": lease.token,
        "upload_lease_expires_at": now + timedelta(seconds=KB_CREATION_STALE_SECONDS),
    }
    claimed = await session.scalar(
        insert(KBCreationResourceLedgerModel)
        .values(**values)
        .on_conflict_do_update(
            constraint="uq_kb_creation_resource",
            set_=values,
            where=sa.or_(
                KBCreationResourceLedgerModel.upload_lease_token.is_(None),
                KBCreationResourceLedgerModel.upload_lease_expires_at <= now,
            ),
        )
        .returning(KBCreationResourceLedgerModel.id)
    )
    return lease if claimed is not None else None


async def claim_generated_resources(ownership: CreationWorkerOwnership, *, kb_id: UUID) -> GeneratedResourceLease:
    async with get_async_session() as session:
        await lock_creation_worker_in_session(session, ownership, kb_id=kb_id)
        lease = await claim_generated_resources_in_session(
            session, operation_id=ownership.operation_id, attempt_id=ownership.attempt_id, kb_id=kb_id
        )
        if lease is None:
            raise CreationConflictError("Previous generated-resource work has not settled")
        await session.commit()
    return lease


async def release_generated_resources(lease: GeneratedResourceLease) -> None:
    """Release only after the work and every blocking transfer have settled."""
    async with get_async_session() as session:
        released = await session.scalar(
            sa.update(KBCreationResourceLedgerModel)
            .where(
                KBCreationResourceLedgerModel.operation_id == lease.operation_id,
                KBCreationResourceLedgerModel.resource_type == "storage_prefix",
                KBCreationResourceLedgerModel.resource_key == lease.resource_key,
                KBCreationResourceLedgerModel.upload_lease_token == lease.token,
            )
            .values(
                status=sa.case(
                    (KBCreationResourceLedgerModel.status == "uploading", "present"),
                    else_=KBCreationResourceLedgerModel.status,
                ),
                upload_lease_token=None,
                upload_lease_expires_at=None,
            )
            .returning(KBCreationResourceLedgerModel.id)
        )
        if released is None:
            raise CreationConflictError("Generated-resource lease was replaced before release")
        await session.commit()


async def run_with_generated_resource_heartbeat(work: Coroutine[Any, Any, Any], lease: GeneratedResourceLease) -> Any:
    """Keep cleanup fenced even while cancelled work drains its SDK executor."""

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(max(0.01, min(30.0, KB_CREATION_STALE_SECONDS / 3)))
            now = datetime.now(timezone.utc)
            async with get_async_session() as session:
                renewed = await session.scalar(
                    sa.update(KBCreationResourceLedgerModel)
                    .where(
                        KBCreationResourceLedgerModel.operation_id == lease.operation_id,
                        KBCreationResourceLedgerModel.resource_type == "storage_prefix",
                        KBCreationResourceLedgerModel.resource_key == lease.resource_key,
                        KBCreationResourceLedgerModel.upload_lease_token == lease.token,
                        KBCreationResourceLedgerModel.upload_lease_expires_at > now,
                    )
                    .values(upload_lease_expires_at=now + timedelta(seconds=KB_CREATION_STALE_SECONDS))
                    .returning(KBCreationResourceLedgerModel.id)
                )
                await session.commit()
            if renewed is None:
                raise CreationConflictError("Generated-resource lease was lost")

    work_task = asyncio.create_task(work)
    heartbeat_task = asyncio.create_task(heartbeat())

    async def settle() -> None:
        if not work_task.done():
            work_task.cancel()
        try:
            await asyncio.gather(work_task, return_exceptions=True)
        finally:
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
            await release_generated_resources(lease)

    try:
        done, _ = await asyncio.wait({work_task, heartbeat_task}, return_when=asyncio.FIRST_COMPLETED)
        if heartbeat_task in done:
            await heartbeat_task
        return await work_task
    finally:
        await await_cancellation_safe(settle())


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
