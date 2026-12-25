"""Short durable write intents: a retired KB's purge must never overtake outstanding object-store I/O."""

import asyncio
from collections.abc import Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import os
import socket
from typing import Any
from uuid import UUID, uuid4

from botocore.exceptions import ClientError, NoCredentialsError, PartialCredentialsError
import sqlalchemy as sa

from agentflow_core.database.connection import get_current_tenant, get_database, tenant_context
from agentflow_core.database.job_control.job_claim import current_job_claim
from agentflow_core.database.job_control.job_claim_fence import fence_active_job_claim_in_session
from agentflow_core.database.migration_models import KnowledgeBaseModel, KnowledgeBaseStorageWrite
from agentflow_core.domain_errors import SourceGenerationConflict
from agentflow_core.storage.errors import S3PurgeIncomplete
from agentflow_core.storage.slide_asset_keys import slide_asset_original_key
from agentflow_core.utils.async_tasks import await_cancellation_safe
from agentflow_core.utils.db_session import session_scope


class _ProcessIdentity:
    """This writer process's identity; a forked child gets a fresh one on first use."""

    __slots__ = ("pid", "process_id", "started")

    def __init__(self) -> None:
        self.pid = os.getpid()
        self.process_id = uuid4()
        self.started = datetime.now(timezone.utc)

    def current(self) -> tuple[int, UUID, datetime]:
        if os.getpid() != self.pid:
            self.pid, self.process_id, self.started = os.getpid(), uuid4(), datetime.now(timezone.utc)
        return self.pid, self.process_id, self.started


_process = _ProcessIdentity()


@dataclass(frozen=True)
class KBStorageWrite:
    id: UUID
    tenant: str
    kb_id: UUID
    writer_process_id: UUID


@asynccontextmanager
async def _storage_session(tenant: str):
    """Own a session: an intent commits on its own, before or after the object-store I/O, never in a caller's."""
    if get_current_tenant() not in (None, tenant):
        raise ValueError("KB storage tenant differs from the active database tenant")
    async with tenant_context(tenant):
        db = await get_database()
        async with session_scope(db, None) as session:
            yield session


def _process_identity() -> tuple[int, UUID, datetime]:
    return _process.current()


def kb_id_from_object_key(key: str) -> UUID | None:
    parts = key.split("/", 2)
    if parts[0] != "knowledge_bases":
        return None
    if len(parts) != 3 or not parts[2]:
        raise ValueError("KB storage writes require a complete object key")
    kb_id = UUID(parts[1])
    if str(kb_id) != parts[1]:
        raise ValueError("KB storage key requires a canonical UUID segment")
    return kb_id


async def capture_kb_storage_identity(tenant: str, object_key: str) -> datetime | None:
    """Capture the live incarnation before an expensive derivative operation starts."""
    kb_id = kb_id_from_object_key(object_key)
    if kb_id is None:
        return None
    async with _storage_session(tenant) as session:
        created = await session.scalar(sa.select(KnowledgeBaseModel.created_at).where(KnowledgeBaseModel.id == kb_id))
        if created is None:
            raise SourceGenerationConflict("Knowledge base was removed before its storage preparation")
        return created


async def begin_kb_storage_write(
    tenant: str, object_key: str, *, expected_created_at: datetime | None = None
) -> KBStorageWrite | None:
    kb_id = kb_id_from_object_key(object_key)
    if kb_id is None:
        return None
    async with _storage_session(tenant) as session:
        claim = current_job_claim()
        if claim is not None:
            await fence_active_job_claim_in_session(session, claim)
        row = (
            await session.execute(
                sa.select(KnowledgeBaseModel.created_at).where(KnowledgeBaseModel.id == kb_id).with_for_update()
            )
        ).first()
        if row is None:
            raise SourceGenerationConflict("Knowledge base was removed before its storage write")
        if expected_created_at is not None and expected_created_at != row.created_at:
            raise SourceGenerationConflict("Knowledge base storage incarnation changed")
        original = slide_asset_original_key(object_key)
        protected_keys = [object_key, original] if original is not None else [object_key]
        pending_cleanup = await session.scalar(
            sa.text(
                "SELECT EXISTS(SELECT 1 FROM knowledge_base_object_deletions "
                "WHERE kb_id=:kb_id AND completed_at IS NULL "
                "AND object_keys && CAST(:keys AS text[]))"
            ),
            {"kb_id": kb_id, "keys": protected_keys},
        )
        if pending_cleanup:
            raise SourceGenerationConflict(
                "Knowledge base object cleanup is pending; retry after its receipt completes"
            )
        pid, process_id, started = _process_identity()
        ticket = KBStorageWrite(uuid4(), tenant, kb_id, process_id)
        session.add(
            KnowledgeBaseStorageWrite(
                id=ticket.id,
                kb_id=kb_id,
                kb_created_at=row.created_at,
                object_key=object_key,
                operation="put",
                writer_process_id=process_id,
                writer_instance=socket.gethostname(),
                writer_pid=pid,
                writer_started_at=started,
                writer_job_id=claim.job_id if claim is not None else None,
            )
        )
        await session.commit()
    return ticket


async def settle_kb_storage_write(ticket: KBStorageWrite, *, error_type: str | None = None) -> None:
    """Known completion removes an intent; uncertain transport outcomes retain metadata for reconciliation."""
    async with _storage_session(ticket.tenant) as session:
        # Match the worker/reconciliation lock order: job before storage intents.
        await session.execute(
            sa.text(
                "SELECT j.id FROM batch_jobs j WHERE j.id IN ("
                "SELECT job_id FROM knowledge_base_deletions WHERE kb_id=:kb_id AND completed_at IS NULL UNION "
                "SELECT job_id FROM knowledge_base_object_deletions WHERE kb_id=:kb_id AND completed_at IS NULL) "
                "ORDER BY j.id FOR UPDATE OF j"
            ),
            {"kb_id": ticket.kb_id},
        )
        where = (
            KnowledgeBaseStorageWrite.id == ticket.id,
            KnowledgeBaseStorageWrite.writer_process_id == ticket.writer_process_id,
            KnowledgeBaseStorageWrite.kb_id == ticket.kb_id,
        )
        if error_type is None:
            await session.execute(sa.delete(KnowledgeBaseStorageWrite).where(*where))
            await session.execute(
                sa.text(
                    "UPDATE batch_jobs j SET run_after=LEAST(j.run_after, NOW()) WHERE j.status='queued' AND j.id IN ("
                    "SELECT job_id FROM knowledge_base_deletions WHERE kb_id=:kb_id AND completed_at IS NULL UNION "
                    "SELECT job_id FROM knowledge_base_object_deletions WHERE kb_id=:kb_id AND completed_at IS NULL)"
                ),
                {"kb_id": ticket.kb_id},
            )
        else:
            await session.execute(sa.update(KnowledgeBaseStorageWrite).where(*where).values(last_error_type=error_type))
        await session.commit()


async def execute_purge_with_intent(ticket: KBStorageWrite, operation: Coroutine[Any, Any, None]) -> None:
    """Keep uncertain or crashed SDK work visible; wait for known cancellation completion."""

    task = asyncio.create_task(operation)

    async def wait_operation() -> None:
        await task

    try:
        await await_cancellation_safe(wait_operation())
    finally:
        error = None if task.done() and not task.cancelled() else asyncio.CancelledError()
        if error is None:
            error = task.exception()
        known = error is None or isinstance(
            error, (ClientError, NoCredentialsError, PartialCredentialsError, S3PurgeIncomplete)
        )
        await await_cancellation_safe(
            settle_kb_storage_write(ticket, error_type=None if known else type(error).__name__)
        )
