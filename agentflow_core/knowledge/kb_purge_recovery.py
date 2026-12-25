"""Metadata-only operator inventory and exact, attested reconciliation of orphan storage intents."""

import hashlib
import json
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
import sqlalchemy as sa

from agentflow_core.database.connection import get_database, require_resolved_tenant_name
from agentflow_core.database.migration_models import (
    KnowledgeBaseDeletion,
    KnowledgeBaseModel,
    KnowledgeBaseObjectDeletion,
    KnowledgeBaseStorageWrite,
)
from agentflow_core.knowledge.kb_identity import lock_kb_identity
from agentflow_core.storage.slide_asset_keys import slide_asset_original_key
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class StoppedWriter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    writer_process_id: UUID
    # External stop/drain receipts are hashes, never command output, credentials or storage keys.
    stop_drain_receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class OrphanVerification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant: str
    kind: Literal["knowledge_base", "objects"] = "knowledge_base"
    deletion_id: UUID
    inventory_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    writers: list[StoppedWriter] = Field(min_length=1)
    storage_requests_quiescent: Literal[True]
    storage_quiescence_receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # The operator's durable change record identifies who verified external process/storage state.
    operator_record_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("storage_requests_quiescent", mode="before")
    @classmethod
    def require_explicit_quiescence(cls, value: object) -> Literal[True]:
        if value is not True:
            raise ValueError("Storage quiescence must be explicitly true")
        return True


def _sha256(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def _inventory(session, deletion_id: UUID, *, kind: str = "knowledge_base") -> dict:
    tenant = require_resolved_tenant_name()
    model = KnowledgeBaseObjectDeletion if kind == "objects" else KnowledgeBaseDeletion
    receipt = await session.get(model, deletion_id)
    if receipt is None:
        raise ValueError("KB deletion receipt was not found")
    rows = (
        (
            await session.execute(
                sa.select(KnowledgeBaseStorageWrite)
                .where(KnowledgeBaseStorageWrite.kb_id == receipt.kb_id)
                .order_by(KnowledgeBaseStorageWrite.id)
            )
        )
        .scalars()
        .all()
    )
    if kind == "objects":
        rows = [
            row
            for row in rows
            if row.writer_job_id == receipt.job_id
            or (
                row.operation == "put"
                and (
                    row.object_key in receipt.object_keys
                    or slide_asset_original_key(row.object_key) in receipt.object_keys
                )
            )
        ]
    result = {
        "kind": kind,
        "tenant": tenant,
        "deletion_id": str(deletion_id),
        "knowledge_base_id": str(receipt.kb_id),
        "completed_at": receipt.completed_at.isoformat() if receipt.completed_at is not None else None,
        "job_id": receipt.job_id,
        "attempts": receipt.attempts,
        "last_error_code": receipt.last_error_code,
        "pending_operations": [
            {
                "id": str(row.id),
                "operation": row.operation,
                "object_key_sha256": hashlib.sha256(row.object_key.encode()).hexdigest(),
                "writer_process_id": str(row.writer_process_id),
                "writer_instance": row.writer_instance,
                "writer_pid": row.writer_pid,
                "writer_started_at": row.writer_started_at.isoformat(),
                "writer_job_id": row.writer_job_id,
                "last_error_type": row.last_error_type,
                "created_at": row.created_at.isoformat(),
            }
            for row in rows
        ],
    }
    if kind == "objects":
        result["object_count"] = len(receipt.object_keys)
        result["object_keys_sha256"] = _sha256(sorted(receipt.object_keys))
    # Attempts/errors may change during normal retries. The CAS binds the immutable intent set and identity.
    result["inventory_sha256"] = _sha256(
        {
            "tenant": tenant,
            "kind": kind,
            "deletion_id": str(deletion_id),
            "knowledge_base_id": str(receipt.kb_id),
            "pending_operations": result["pending_operations"],
            "object_keys_sha256": result.get("object_keys_sha256"),
        }
    )
    return result


async def inventory_kb_purge(
    deletion_id: UUID,
    *,
    kind: Literal["knowledge_base", "objects"] = "knowledge_base",
    session: "AsyncSession | None" = None,
) -> dict:
    db = await get_database()
    async with session_scope(db, session) as scoped:
        return await _inventory(scoped, deletion_id, kind=kind)


async def reconcile_kb_purge(verification: OrphanVerification, *, session: "AsyncSession | None" = None) -> dict:
    """A privileged operator attests external quiescence; code never infers it from age or process IDs."""
    if verification.tenant != require_resolved_tenant_name():
        raise ValueError("Verification tenant differs from active database tenant")
    db = await get_database()
    async with write_scope(db, session) as scoped:
        model = KnowledgeBaseObjectDeletion if verification.kind == "objects" else KnowledgeBaseDeletion
        receipt = await scoped.get(model, verification.deletion_id)
        if receipt is None:
            raise ValueError("KB deletion receipt was not found")
        job = (
            await scoped.execute(
                sa.text("SELECT status FROM batch_jobs WHERE id=:id FOR UPDATE"), {"id": receipt.job_id}
            )
        ).scalar_one_or_none()
        if job != "queued":
            raise ValueError("Purge must be queued after stopped-worker lease recovery before reconciliation")
        await lock_kb_identity(scoped, str(receipt.kb_id))
        receipt = await scoped.scalar(
            sa.select(model)
            .where(model.id == verification.deletion_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if receipt is None:
            raise ValueError("KB deletion receipt disappeared")
        if receipt.completed_at is not None:
            raise ValueError("KB deletion is already complete")
        if verification.kind == "knowledge_base" and await scoped.scalar(
            sa.select(KnowledgeBaseModel.id).where(KnowledgeBaseModel.id == receipt.kb_id)
        ):
            raise ValueError("Live knowledge base storage cannot be reconciled as orphaned")
        await scoped.execute(
            sa.select(KnowledgeBaseStorageWrite.id)
            .where(KnowledgeBaseStorageWrite.kb_id == receipt.kb_id)
            .with_for_update()
        )
        current = await _inventory(scoped, verification.deletion_id, kind=verification.kind)
        if current["inventory_sha256"] != verification.inventory_sha256:
            raise ValueError("Storage intent inventory changed; inspect a fresh inventory")
        writers = {str(writer.writer_process_id) for writer in verification.writers}
        expected = {item["writer_process_id"] for item in current["pending_operations"]}
        if writers != expected or len(writers) != len(verification.writers):
            raise ValueError("Verification must cover every distinct writer process exactly once")
        ids = [UUID(item["id"]) for item in current["pending_operations"]]
        await scoped.execute(sa.delete(KnowledgeBaseStorageWrite).where(KnowledgeBaseStorageWrite.id.in_(ids)))
        receipt.orphan_verification_digest = _sha256(verification.model_dump(mode="json"))
        await scoped.execute(
            sa.text("UPDATE batch_jobs SET run_after=NOW() WHERE id=:id AND status='queued'"),
            {"id": receipt.job_id},
        )
    return await inventory_kb_purge(verification.deletion_id, kind=verification.kind, session=session)
