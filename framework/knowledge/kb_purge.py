"""Durable logical deletion receipts and retryable physical purge jobs."""

import asyncio
from datetime import datetime, timezone
import socket
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.batch.job_store import (
    JobMetadata,
    create_job_in_session,
    defer_processing_job,
    mark_completed_in_session,
    mark_processing,
    run_with_processing_lease,
)
from framework.database.connection import get_database, require_resolved_tenant_name
from framework.database.job_control.job_claim import BatchJobClaimLost, BatchJobOwnership
from framework.database.job_control.job_claim_fence import fence_active_job_claim_in_session
from framework.database.migration_models import KnowledgeBaseDeletion, KnowledgeBaseModel, KnowledgeBaseStorageWrite
from framework.knowledge.upload_staging import cleanup_kb_data, cleanup_legacy_kb_source_paths
from framework.logging.enhanced_logger import get_logger
from framework.storage.kb_storage_writes import KBStorageWrite, _process_identity, execute_purge_with_intent
from framework.storage.s3_service import get_s3_service
from framework.utils.db_session import write_scope

logger = get_logger()

KB_PURGE_OPERATION = "kb_purge"


class KBPurgePending(RuntimeError):
    """Known incomplete physical cleanup; durable work must remain claimable."""


async def lock_kb_identity(session: AsyncSession, kb_id: str) -> None:
    if str(UUID(kb_id)) != kb_id:
        raise ValueError("KB lifecycle identity requires a canonical UUID")
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"), {"identity": f"kb-storage:{kb_id}"}
    )


async def request_purge_in_session(
    session: AsyncSession,
    *,
    kb_id: str,
    kb_name: str,
    kb_created_at: datetime | None,
    config: dict[str, Any] | None,
    requested_by_user_id: str | None,
    include_legacy_uploads: bool,
) -> str:
    """Called under the lifecycle identity lock before the logical deletion commits."""
    existing = await session.scalar(
        sa.select(KnowledgeBaseDeletion).where(
            KnowledgeBaseDeletion.kb_id == UUID(kb_id), KnowledgeBaseDeletion.completed_at.is_(None)
        )
    )
    if existing is not None:
        return str(existing.id)
    paths = config.get("source_paths", []) if config is not None else []
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        raise ValueError("KB purge requires exact persisted source paths")
    deletion_id = uuid4()
    job_id = f"kb_purge_{deletion_id.hex}"
    await create_job_in_session(
        session,
        job_id=job_id,
        user_id=requested_by_user_id,
        items=[],
        metadata=JobMetadata(
            operation=KB_PURGE_OPERATION,
            config={"deletion_id": str(deletion_id)},
            runtime_scope_snapshot=None,
        ),
    )
    session.add(
        KnowledgeBaseDeletion(
            id=deletion_id,
            kb_id=UUID(kb_id),
            kb_created_at=kb_created_at,
            requested_by_user_id=requested_by_user_id,
            kb_name=kb_name,
            source_paths=list(paths),
            include_legacy_uploads=include_legacy_uploads,
            job_id=job_id,
        )
    )
    return str(deletion_id)


async def _prepare_purge(deletion_id: UUID, ownership: BatchJobOwnership, *, session: AsyncSession | None = None):
    db = await get_database()
    async with write_scope(db, session) as scoped:
        await fence_active_job_claim_in_session(scoped, ownership)
        receipt = await scoped.scalar(
            sa.select(KnowledgeBaseDeletion)
            .where(KnowledgeBaseDeletion.id == deletion_id, KnowledgeBaseDeletion.job_id == ownership.job_id)
            .with_for_update()
        )
        if receipt is None:
            raise KBPurgePending("purge_receipt_missing")
        if receipt.completed_at is not None:
            await mark_completed_in_session(scoped, ownership)
            return None
        receipt.attempts += 1
        live = await scoped.scalar(sa.select(KnowledgeBaseModel.id).where(KnowledgeBaseModel.id == receipt.kb_id))
        pending = await scoped.scalar(
            sa.select(sa.func.count())
            .select_from(KnowledgeBaseStorageWrite)
            .where(KnowledgeBaseStorageWrite.kb_id == receipt.kb_id)
        )
        reason = "live_kb_identity" if live is not None else "storage_writes_unsettled" if pending else None
        if reason is not None:
            receipt.last_error_code = reason  # commits with the attempt; raised after the block
        elif receipt.kb_name is None:
            raise KBPurgePending("purge_metadata_missing")
        else:
            pid, process_id, started = _process_identity()
            ticket = KBStorageWrite(uuid4(), require_resolved_tenant_name(), receipt.kb_id, process_id)
            scoped.add(
                KnowledgeBaseStorageWrite(
                    id=ticket.id,
                    kb_id=receipt.kb_id,
                    kb_created_at=receipt.kb_created_at,
                    object_key=f"knowledge_bases/{receipt.kb_id}/",
                    operation="purge",
                    writer_process_id=process_id,
                    writer_instance=socket.gethostname(),
                    writer_pid=pid,
                    writer_started_at=started,
                    writer_job_id=ownership.job_id,
                )
            )
            return (ticket, receipt.kb_name, list(receipt.source_paths), receipt.include_legacy_uploads)
    raise KBPurgePending(reason)


async def _record_failure(
    deletion_id: UUID, code: str, ownership: BatchJobOwnership, *, session: AsyncSession | None = None
) -> None:
    db = await get_database()
    async with write_scope(db, session) as scoped:
        await fence_active_job_claim_in_session(scoped, ownership)
        await scoped.execute(
            sa.update(KnowledgeBaseDeletion)
            .where(KnowledgeBaseDeletion.id == deletion_id, KnowledgeBaseDeletion.completed_at.is_(None))
            .values(last_error_code=code)
        )


async def _run_purge(deletion_id: UUID, ownership: BatchJobOwnership) -> None:

    storage = get_s3_service(require_resolved_tenant_name())
    state = await _prepare_purge(deletion_id, ownership)
    if state is None:
        return
    ticket, kb_name, source_paths, include_legacy = state
    await execute_purge_with_intent(ticket, storage.purge_kb_files(str(ticket.kb_id)))
    await cleanup_kb_data(tenant=ticket.tenant, kb_id=str(ticket.kb_id))
    if include_legacy and not cleanup_legacy_kb_source_paths(kb_name=kb_name, source_paths=source_paths):
        raise KBPurgePending("tracked_local_cleanup_unverified")
    db = await get_database()
    async with write_scope(db, None) as session:
        await fence_active_job_claim_in_session(session, ownership)
        await session.execute(
            sa.update(KnowledgeBaseDeletion)
            .where(KnowledgeBaseDeletion.id == deletion_id)
            .values(completed_at=datetime.now(timezone.utc), last_error_code=None, source_paths=[], kb_name=None)
        )
        # A verified whole-prefix purge also satisfies queued exact-key receipts.
        await session.execute(
            sa.text(
                "UPDATE knowledge_base_object_deletions SET completed_at=NOW(), last_error_code=NULL "
                "WHERE kb_id=:kb_id AND completed_at IS NULL"
            ),
            {"kb_id": ticket.kb_id},
        )
        await mark_completed_in_session(session, ownership)


async def process_kb_purge_job(*, job_id: str, request_payload: dict[str, Any], tenant_id: str) -> None:
    if tenant_id != require_resolved_tenant_name():
        raise ValueError("KB purge job tenant differs from the active database tenant")
    deletion_id = UUID(request_payload["deletion_id"])
    ownership = await mark_processing(job_id)
    if ownership is None:
        return
    try:
        await run_with_processing_lease(_run_purge(deletion_id, ownership), ownership)
    except BatchJobClaimLost:
        return
    except asyncio.CancelledError:
        raise  # The retained job and activity intent make crash/cancellation recoverable.
    except Exception as error:  # noqa: BLE001 — durable job retains cleanup failures for retry.
        logger.warning("KB purge failed", event="kb.purge_failed", exc_info=True)
        code = str(error) if isinstance(error, KBPurgePending) else f"purge_unavailable:{type(error).__name__}"
        await _record_failure(deletion_id, code, ownership)
        await defer_processing_job(ownership, code, delay_seconds=2 ** min(ownership.generation, 10))
