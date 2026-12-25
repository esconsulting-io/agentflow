"""Durable exact-key cleanup, committed before source chunks disappear."""

from __future__ import annotations

import asyncio
import socket
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import sqlalchemy as sa

from agentflow_core.batch.job_store import (
    defer_processing_job,
    mark_completed_in_session,
    mark_processing,
    run_with_processing_lease,
)
from agentflow_core.batch.kb_purge import KBPurgePending
from agentflow_core.database.connection import get_database, require_resolved_tenant_name
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost
from agentflow_core.database.job_control.job_claim_fence import fence_active_job_claim_in_session
from agentflow_core.database.migration_models import KnowledgeBaseObjectDeletion, KnowledgeBaseStorageWrite
from agentflow_core.knowledge.kb_identity import lock_kb_identity
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.storage.kb_storage_writes import KBStorageWrite, _process_identity, execute_purge_with_intent
from agentflow_core.storage.s3_service import get_s3_service
from agentflow_core.storage.slide_asset_keys import slide_asset_original_key
from agentflow_core.utils.db_session import write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()


async def _prepare_object_purge(deletion_id: UUID, ownership, *, session: AsyncSession | None = None):

    db = await get_database()
    async with write_scope(db, session) as scoped:
        await fence_active_job_claim_in_session(scoped, ownership)
        receipt = await scoped.scalar(
            sa.select(KnowledgeBaseObjectDeletion)
            .where(
                KnowledgeBaseObjectDeletion.id == deletion_id, KnowledgeBaseObjectDeletion.job_id == ownership.job_id
            )
            .with_for_update()
        )
        if receipt is None:
            raise KBPurgePending("object_purge_receipt_missing")
        if receipt.completed_at is not None:
            await mark_completed_in_session(scoped, ownership)
            return None
        await lock_kb_identity(scoped, str(receipt.kb_id))
        created_at = await scoped.scalar(
            sa.text("SELECT created_at FROM knowledge_bases WHERE id=:id FOR UPDATE"), {"id": receipt.kb_id}
        )
        if created_at is not None and created_at != receipt.kb_created_at:
            raise KBPurgePending("kb_identity_changed")
        keys = list(receipt.object_keys)
        referenced = await scoped.scalar(
            sa.text(
                "SELECT EXISTS(SELECT 1 FROM kb_documents WHERE kb_id=:id AND "
                "(s3_key=ANY(CAST(:keys AS text[])) OR "
                "chunk_metadata #>> '{kb_source_text,object_key}'=ANY(CAST(:keys AS text[])))) "
                "OR EXISTS(SELECT 1 FROM kb_source_files WHERE kb_id=:id AND state<>'removed' "
                "AND object_key=ANY(CAST(:keys AS text[])))"
            ),
            {"id": receipt.kb_id, "keys": keys},
        )
        pending = list(
            await scoped.scalars(
                sa.select(KnowledgeBaseStorageWrite).where(KnowledgeBaseStorageWrite.kb_id == receipt.kb_id)
            )
        )
        if referenced:
            raise KBPurgePending("live_object_references")
        if any(
            row.writer_job_id == ownership.job_id
            or (row.operation == "put" and (row.object_key in keys or slide_asset_original_key(row.object_key) in keys))
            for row in pending
        ):
            raise KBPurgePending("storage_writes_unsettled")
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
        receipt.attempts += 1
        return ticket, keys


async def _run_object_purge(deletion_id: UUID, ownership) -> None:

    state = await _prepare_object_purge(deletion_id, ownership)
    if state is None:
        return
    ticket, keys = state
    await execute_purge_with_intent(ticket, get_s3_service(ticket.tenant).purge_kb_object_keys(str(ticket.kb_id), keys))
    db = await get_database()
    async with write_scope(db, None) as session:
        await fence_active_job_claim_in_session(session, ownership)
        await session.execute(
            sa.update(KnowledgeBaseObjectDeletion)
            .where(KnowledgeBaseObjectDeletion.id == deletion_id)
            .values(completed_at=sa.func.now(), last_error_code=None)
        )
        await mark_completed_in_session(session, ownership)


async def process_kb_object_purge_job(*, job_id: str, request_payload: dict[str, Any], tenant_id: str) -> None:

    if tenant_id != require_resolved_tenant_name():
        raise ValueError("Object purge job tenant differs from active database tenant")
    deletion_id = UUID(request_payload["deletion_id"])
    ownership = await mark_processing(job_id)
    if ownership is None:
        return
    try:
        await run_with_processing_lease(_run_object_purge(deletion_id, ownership), ownership)
    except BatchJobClaimLost:
        return
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001 - durable work retains cleanup failures for retry
        logger.warning("KB object purge failed", event="kb.object_purge_failed", exc_info=True)
        code = str(error) if isinstance(error, KBPurgePending) else f"object_purge_unavailable:{type(error).__name__}"
        db = await get_database()
        async with write_scope(db, None) as session:
            await fence_active_job_claim_in_session(session, ownership)
            await session.execute(
                sa.update(KnowledgeBaseObjectDeletion)
                .where(
                    KnowledgeBaseObjectDeletion.id == deletion_id, KnowledgeBaseObjectDeletion.completed_at.is_(None)
                )
                .values(last_error_code=code)
            )
        await defer_processing_job(ownership, code, delay_seconds=2 ** min(ownership.generation, 10))
