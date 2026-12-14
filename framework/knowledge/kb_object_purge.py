"""Durable exact-key cleanup, committed before source chunks disappear."""

from __future__ import annotations

import asyncio
import socket
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import sqlalchemy as sa

from framework.batch.job_store import (
    JobMetadata,
    create_maintenance_job_on_connection,
    defer_processing_job,
    mark_completed_in_session,
    mark_processing,
    run_with_processing_lease,
)
from framework.database.connection import get_database, require_resolved_tenant_name
from framework.database.job_control.job_claim import BatchJobClaimLost
from framework.database.job_control.job_claim_fence import fence_active_job_claim_in_session
from framework.database.migration_models import KnowledgeBaseObjectDeletion, KnowledgeBaseStorageWrite
from framework.knowledge.kb_purge import KBPurgePending, lock_kb_identity
from framework.logging.enhanced_logger import get_logger
from framework.storage.kb_storage_writes import KBStorageWrite, _process_identity, execute_purge_with_intent
from framework.storage.s3_service import get_s3_service
from framework.storage.slide_asset_keys import slide_asset_original_key
from framework.storage.source_keys import validate_kb_source_object_key
from framework.utils.db_session import write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

KB_OBJECT_PURGE_OPERATION = "kb_object_purge"


async def request_object_purge_on_connection(
    connection: Any, *, kb_id: str, object_keys: list[str], removed_document_ids: list[str]
) -> list[str]:
    """The caller owns the KB/source lock and transaction; no SDK I/O happens here."""
    identity = UUID(kb_id)
    if str(identity) != kb_id:
        raise ValueError("Object deletion requires the canonical KB identifier")
    selected = list(dict.fromkeys(object_keys))
    if not selected:
        return []
    for key in selected:
        validate_kb_source_object_key(key, kb_id=str(kb_id))
    created_at = await connection.fetchval("SELECT created_at FROM knowledge_bases WHERE id=$1 FOR UPDATE", identity)
    if created_at is None:
        raise ValueError("Knowledge base disappeared before object deletion admission")
    retained = await connection.fetch(
        "SELECT DISTINCT s3_key AS object_key FROM kb_documents WHERE kb_id=$1 AND s3_key=ANY($2::text[]) "
        "AND NOT (document_id=ANY($3::text[])) UNION "
        "SELECT chunk_metadata #>> '{kb_source_text,object_key}' AS object_key FROM kb_documents "
        "WHERE kb_id=$1 AND chunk_metadata #>> '{kb_source_text,object_key}'=ANY($2::text[]) "
        "AND NOT (document_id=ANY($3::text[])) UNION SELECT object_key FROM kb_source_files "
        "WHERE kb_id=$1 AND object_key=ANY($2::text[]) AND state<>'removed' UNION "
        "SELECT keys.object_key FROM knowledge_base_object_deletions d "
        "CROSS JOIN LATERAL unnest(d.object_keys) keys(object_key) "
        "WHERE d.kb_id=$1 AND d.completed_at IS NULL AND d.object_keys && $2::text[] "
        "AND keys.object_key=ANY($2::text[])",
        identity,
        selected,
        removed_document_ids,
    )
    retained_keys = {row["object_key"] for row in retained}
    pending = [key for key in selected if key not in retained_keys]
    receipt_ids = []
    for start in range(0, len(pending), 1000):
        deletion_id = uuid4()
        job_id = f"kb_objects_purge_{deletion_id.hex}"
        await create_maintenance_job_on_connection(
            connection,
            job_id=job_id,
            metadata=JobMetadata(
                operation=KB_OBJECT_PURGE_OPERATION,
                config={"deletion_id": str(deletion_id)},
                runtime_scope_snapshot=None,
            ),
        )
        await connection.execute(
            "INSERT INTO knowledge_base_object_deletions(id,kb_id,kb_created_at,object_keys,job_id) "
            "VALUES($1,$2,$3,$4,$5)",
            deletion_id,
            identity,
            created_at,
            pending[start : start + 1000],
            job_id,
        )
        receipt_ids.append(str(deletion_id))
    return receipt_ids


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
