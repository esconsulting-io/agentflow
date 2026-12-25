"""Operator-admitted, resumable extracted-text publication without re-embedding legacy chunks."""

import asyncio
from datetime import datetime
import hashlib
import json
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
import sqlalchemy as sa

from agentflow_core.batch.job_store import (
    claim_job_in_session,
    create_job_in_session,
    defer_processing_job,
    mark_completed_in_session,
    run_with_processing_lease,
    save_results_in_session,
)
from agentflow_core.batch.kb_purge import KBPurgePending
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import require_resolved_tenant_name, tenant_session_scope, tenant_write_scope
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost, job_claim_scope
from agentflow_core.database.job_control.job_claim_fence import fence_active_job_claim_in_session
from agentflow_core.job_admission import JobMetadata
from agentflow_core.knowledge.kb_identity import lock_kb_identity
from agentflow_core.knowledge.kb_object_purge import request_object_purge_on_connection
from agentflow_core.knowledge.kb_source_objects import KBSourceObjectIntegrityError, read_kb_source_object
from agentflow_core.knowledge.source_files import ExactDocumentId
from agentflow_core.knowledge.source_text import SourceTextReference, validate_source_text
from agentflow_core.knowledge.sources.file import extract_file_bytes
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.storage.s3_service import get_s3_service
from agentflow_core.storage.source_keys import validate_kb_source_object_key

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

OPERATION = "kb_legacy_extraction"
MAX_BYTES = settings.AGENTFLOW_FILE_TOOL_MAX_KB_DOCUMENT_BYTES


class LegacyExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    kb_id: str
    kb_created_at: datetime
    document_id: ExactDocumentId
    source_file: str = Field(min_length=1)
    original_key: str
    original_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    processing_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    generation: str | None


_DOCUMENTS = sa.text("""
    SELECT d.document_id, MIN(d.source_file) AS source_file, MIN(d.s3_key) AS original_key,
           MIN(d.file_hash) AS original_sha256,
           MIN(d.kb_cache_fingerprint) AS processing_fingerprint,
           COUNT(DISTINCT (d.source_file, d.s3_key, d.file_hash,
                           d.kb_cache_fingerprint)) AS identities,
           BOOL_OR(d.chunk_metadata ? 'kb_source_text') AS extracted,
           MAX(s.generation::text) AS generation, MAX(s.state) AS custody_state
    FROM kb_documents d LEFT JOIN kb_source_files s ON s.kb_id=d.kb_id AND s.document_id=d.document_id
    WHERE d.kb_id=:kb_id AND (CAST(:document_id AS text) IS NULL OR d.document_id=CAST(:document_id AS text))
      AND (CAST(:after AS text) IS NULL OR d.document_id>CAST(:after AS text))
    GROUP BY d.document_id ORDER BY d.document_id LIMIT :limit
""")


async def _inventory(session, kb_id: str, *, document_id=None, after=None, limit=100):
    if str(UUID(kb_id)) != kb_id:
        raise ValueError("A canonical KB UUID is required")
    kb = (
        await session.execute(sa.text("SELECT created_at FROM knowledge_bases WHERE id=:id"), {"id": UUID(kb_id)})
    ).first()
    if kb is None:
        return None, []
    rows = (
        (
            await session.execute(
                _DOCUMENTS, {"kb_id": UUID(kb_id), "document_id": document_id, "after": after, "limit": limit}
            )
        )
        .mappings()
        .all()
    )
    candidates = []
    for row in rows:
        reason, snapshot = "eligible", None
        if row["extracted"]:
            reason = "already_extracted"
        elif row["identities"] != 1 or row["custody_state"] not in (None, "indexed"):
            reason = "ambiguous_or_unpublished"
        else:
            try:
                validate_kb_source_object_key(row["original_key"], kb_id=kb_id)
                snapshot = LegacyExtraction(
                    kb_id=kb_id,
                    kb_created_at=kb.created_at,
                    **{
                        name: row[name]
                        for name in (
                            "document_id",
                            "source_file",
                            "original_key",
                            "original_sha256",
                            "processing_fingerprint",
                            "generation",
                        )
                    },
                )
            except ValueError:
                reason = "unverified_identity"
        candidates.append((row["document_id"], reason, snapshot))
    return kb.created_at, candidates


async def inventory_legacy_extractions(
    kb_id: str, *, after: str | None = None, limit: int = 100, session: "AsyncSession | None" = None
) -> dict[str, Any]:
    """Metadata-only bounded inventory; no source keys, names, text or credentials leave this API."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Inventory limit must be between 1 and 100")
    async with tenant_session_scope(session) as scoped:
        identity, rows = await _inventory(scoped, kb_id, after=after, limit=limit)
    counts: dict[str, int] = {}
    for _, reason, _ in rows:
        counts[reason] = counts.get(reason, 0) + 1
    return {
        "kb_id": kb_id,
        "exists": identity is not None,
        "counts": counts,
        "documents": [{"document_id": identity, "status": reason} for identity, reason, _ in rows],
        "next_cursor": rows[-1][0] if len(rows) == limit else None,
    }


async def _enqueue_extractions(
    kb_id: str, *, document_id=None, after=None, limit=100, session: "AsyncSession | None" = None
) -> dict[str, Any]:
    require_resolved_tenant_name()
    async with tenant_write_scope(session) as scoped:
        await lock_kb_identity(scoped, kb_id)
        await scoped.execute(sa.text("SELECT id FROM knowledge_bases WHERE id=:id FOR UPDATE"), {"id": UUID(kb_id)})
        identity, rows = await _inventory(scoped, kb_id, document_id=document_id, after=after, limit=limit)
        if document_id is not None and (not rows or rows[0][1] != "eligible"):
            raise ValueError("Document has no eligible verified legacy extraction")
        existing = {
            row[0]: row[1]
            for row in (
                await scoped.execute(
                    sa.text("""
                SELECT DISTINCT ON (metadata->'config'->>'document_id')
                       metadata->'config'->>'document_id',id
                FROM batch_jobs WHERE operation=:operation
                  AND metadata->'config'->>'kb_id'=:kb_id
                  AND metadata->'config'->>'document_id'=ANY(:documents)
                  AND status IN ('queued','processing')
                ORDER BY metadata->'config'->>'document_id',created_at,id
            """),
                    {"operation": OPERATION, "kb_id": kb_id, "documents": [row[0] for row in rows]},
                )
            ).all()
        }
        admitted = []
        for doc_id, reason, snapshot in rows:
            if reason != "eligible":
                admitted.append({"document_id": doc_id, "status": reason})
                continue
            job_id = existing.get(doc_id)
            if job_id is None:
                job_id = f"kb_legacy_extract_{uuid4().hex}"
                await create_job_in_session(
                    scoped,
                    job_id=job_id,
                    user_id=None,
                    items=[snapshot.model_dump(mode="json")],
                    metadata=JobMetadata(
                        operation=OPERATION,
                        config={"kb_id": kb_id, "document_id": doc_id},
                        runtime_scope_snapshot=None,
                    ),
                )
            admitted.append({"document_id": doc_id, "status": "admitted", "job_id": job_id})
    return {
        "kb_id": kb_id,
        "exists": identity is not None,
        "documents": admitted,
        "next_cursor": rows[-1][0] if len(rows) == limit else None,
    }


async def enqueue_legacy_extraction(kb_id: str, document_id: str) -> str:
    """Operator authority is explicit tenant database access, not ambient agent read permission."""
    result = await _enqueue_extractions(kb_id, document_id=document_id, limit=1)
    return result["documents"][0]["job_id"]


async def enqueue_legacy_extraction_page(kb_id: str, *, after: str | None = None, limit: int = 100) -> dict[str, Any]:
    """Admit one bounded inventory page atomically; workers recheck custody before publication."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Admission limit must be between 1 and 100")
    return await _enqueue_extractions(kb_id, after=after, limit=limit)


async def legacy_extraction_status(job_id: str, *, session: "AsyncSession | None" = None) -> dict[str, Any]:
    """Operator receipt projection deliberately omits input paths and pending object references."""
    async with tenant_session_scope(session) as scoped:
        row = (
            await scoped.execute(
                sa.text("""
            SELECT j.status,j.error,j.metadata->'config'->>'kb_id' AS kb_id,
                   j.metadata->'config'->>'document_id' AS document_id,i.result,
                   (SELECT COUNT(*) FROM knowledge_base_storage_writes WHERE writer_job_id=j.id) AS pending_writes
            FROM batch_jobs j JOIN batch_job_items i ON i.job_id=j.id AND i.item_index=0
            WHERE j.id=:id AND j.operation=:operation
        """),
                {"id": job_id, "operation": OPERATION},
            )
        ).first()
    if row is None:
        raise ValueError("No legacy extraction job")
    result = row.result or {}
    return {
        "job_id": job_id,
        "kb_id": row.kb_id,
        "document_id": row.document_id,
        "status": row.status,
        "error_code": row.error,
        "pending_storage_writes": row.pending_writes,
        "stage": result.get("outcome", "checkpointed" if "object_key" in result else "admitted"),
        "cleanup_receipt_ids": result.get("cleanup_receipt_ids", []),
    }


async def request_legacy_extraction_cancel(job_id: str, *, kb_id: str, session: "AsyncSession | None" = None) -> None:
    """Cancel means finish/hand off planned object cleanup, never discard the receipt."""
    async with tenant_write_scope(session) as scoped:
        row = (
            await scoped.execute(
                sa.text("""
            UPDATE batch_jobs SET metadata=jsonb_set(metadata,'{config,cancel_requested}','true'::jsonb),
                run_after=NOW(), status=CASE WHEN status='failed' THEN 'queued' ELSE status END,
                completed_at=NULL WHERE id=:id AND operation=:operation
                AND metadata->'config'->>'kb_id'=:kb_id
                AND status IN ('queued','processing','failed') RETURNING id
        """),
                {"id": job_id, "operation": OPERATION, "kb_id": kb_id},
            )
        ).first()
        if row is None:
            raise ValueError("No active legacy extraction job")


def _cancel_requested(value: object) -> bool:
    if value is None:
        return False
    if type(value) is not bool:
        raise ValueError("Legacy extraction cancellation flag must be a boolean")
    return value


async def _require_settled_upload(job_id: str, object_key: str, *, session: "AsyncSession | None" = None) -> None:
    async with tenant_session_scope(session) as scoped:
        pending = await scoped.scalar(
            sa.text("""
            SELECT EXISTS(SELECT 1 FROM knowledge_base_storage_writes
            WHERE writer_job_id=:id AND operation='put' AND object_key=:key)
        """),
            {"id": job_id, "key": object_key},
        )
    if pending:
        raise KBPurgePending("legacy_extraction_upload_outcome_unknown_cancel_and_reconcile")


async def _state(ownership, *, session: "AsyncSession | None" = None):
    async with tenant_write_scope(session) as scoped:
        await fence_active_job_claim_in_session(scoped, ownership)
        row = (
            await scoped.execute(
                sa.text("""
            SELECT i.item_data,i.result,i.status,j.metadata->'config'->'cancel_requested' AS cancel
            FROM batch_job_items i JOIN batch_jobs j ON j.id=i.job_id WHERE i.job_id=:id AND i.item_index=0
        """),
                {"id": ownership.job_id},
            )
        ).one()
        return row


async def _finish(
    ownership,
    snapshot: LegacyExtraction,
    reference: SourceTextReference | None,
    *,
    cancel=False,
    session: "AsyncSession | None" = None,
):
    async with tenant_write_scope(session) as scoped:
        await fence_active_job_claim_in_session(scoped, ownership)
        await lock_kb_identity(scoped, snapshot.kb_id)
        await scoped.execute(
            sa.text("SELECT id FROM knowledge_bases WHERE id=:id FOR UPDATE"), {"id": UUID(snapshot.kb_id)}
        )
        identity, rows = await _inventory(scoped, snapshot.kb_id, document_id=snapshot.document_id, limit=1)
        cancelled = cancel or _cancel_requested(
            await scoped.scalar(
                sa.text("SELECT metadata->'config'->'cancel_requested' FROM batch_jobs WHERE id=:id"),
                {"id": ownership.job_id},
            )
        )
        current = rows[0][2] if rows else None
        publish = not cancelled and reference is not None and current == snapshot
        cleanup_ids = []
        if publish:
            assert reference is not None
            await scoped.execute(
                sa.text("""
                UPDATE kb_documents SET chunk_metadata=
                    jsonb_set(chunk_metadata,'{kb_source_text}',CAST(:reference AS jsonb))
                WHERE kb_id=:kb_id AND document_id=:document_id
            """),
                {
                    "reference": reference.model_dump_json(),
                    "kb_id": UUID(snapshot.kb_id),
                    "document_id": snapshot.document_id,
                },
            )
        elif reference is not None:
            if identity is not None and identity == snapshot.kb_created_at:
                raw = await (await scoped.connection()).get_raw_connection()
                cleanup_ids = await request_object_purge_on_connection(
                    raw.driver_connection,
                    kb_id=snapshot.kb_id,
                    object_keys=[reference.object_key],
                    removed_document_ids=[],
                )
            else:
                covered = await scoped.scalar(
                    sa.text("""
                    SELECT EXISTS(SELECT 1 FROM knowledge_base_deletions WHERE kb_id=:id AND kb_created_at=:created)
                """),
                    {"id": UUID(snapshot.kb_id), "created": snapshot.kb_created_at},
                )
                if not covered:
                    raise KBPurgePending("legacy_extraction_retirement_receipt_missing")
        await save_results_in_session(
            scoped,
            ownership,
            [
                {
                    "index": 0,
                    "success": True,
                    "error": None,
                    "result": {
                        "outcome": "published" if publish else "cancelled" if cancelled else "superseded",
                        "cleanup_receipt_ids": cleanup_ids,
                    },
                }
            ],
        )
        await mark_completed_in_session(scoped, ownership)


async def _run(ownership, tenant: str) -> None:
    state = await _state(ownership)
    if state.status == "completed":
        async with tenant_write_scope(None) as session:
            await fence_active_job_claim_in_session(session, ownership)
            await mark_completed_in_session(session, ownership)
        return
    snapshot = LegacyExtraction.model_validate_json(json.dumps(state.item_data))
    checkpoint = (
        validate_source_text(
            json.dumps(state.result),
            kb_id=snapshot.kb_id,
            document_id=snapshot.document_id,
            original_key=snapshot.original_key,
            original_sha256=snapshot.original_sha256,
            processing_fingerprint=snapshot.processing_fingerprint,
        )
        if state.result is not None
        else None
    )
    output_key = f"knowledge_bases/{snapshot.kb_id}/extracted-backfill-{ownership.job_id}.txt"
    if checkpoint is not None and checkpoint.object_key != output_key:
        raise ValueError("Legacy extraction checkpoint is not owned by this job")
    async with tenant_session_scope(None) as session:
        _, rows = await _inventory(session, snapshot.kb_id, document_id=snapshot.document_id, limit=1)
    cancelled = _cancel_requested(state.cancel)
    if cancelled or not rows or rows[0][2] != snapshot:
        await _finish(ownership, snapshot, checkpoint, cancel=cancelled)
        return
    text = None
    if checkpoint is not None:
        await _require_settled_upload(ownership.job_id, checkpoint.object_key)
        try:
            await read_kb_source_object(
                tenant_id=tenant,
                kb_id=snapshot.kb_id,
                document_id=snapshot.document_id,
                s3_key=checkpoint.object_key,
                max_bytes=MAX_BYTES,
                expected_size_bytes=checkpoint.size_bytes,
                expected_checksum_sha256=checkpoint.checksum_sha256,
            )
        except KBSourceObjectIntegrityError as error:
            if error.reason != "missing_object":
                raise
        else:
            await _finish(ownership, snapshot, checkpoint)
            return
    original = await read_kb_source_object(
        tenant_id=tenant,
        kb_id=snapshot.kb_id,
        document_id=snapshot.document_id,
        s3_key=snapshot.original_key,
        max_bytes=MAX_BYTES,
        expected_checksum_sha256=snapshot.original_sha256,
    )
    text = await extract_file_bytes(original.content, source_name=snapshot.source_file)
    payload = text.encode("utf-8")
    if not text.strip() or len(payload) > MAX_BYTES:
        raise ValueError("Legacy extraction is empty or exceeds the admitted read limit")
    if checkpoint is None:
        checkpoint = SourceTextReference(
            document_id=snapshot.document_id,
            original_key=snapshot.original_key,
            original_sha256=snapshot.original_sha256,
            processing_fingerprint=snapshot.processing_fingerprint,
            object_key=output_key,
            checksum_sha256=hashlib.sha256(payload).hexdigest(),
            size_bytes=len(payload),
        )
        async with tenant_write_scope(None) as session:
            await fence_active_job_claim_in_session(session, ownership)
            await session.execute(
                sa.text(
                    "UPDATE batch_job_items SET result=CAST(:reference AS jsonb) WHERE job_id=:id AND item_index=0"
                ),
                {"reference": checkpoint.model_dump_json(), "id": ownership.job_id},
            )
    if checkpoint.checksum_sha256 != hashlib.sha256(payload).hexdigest() or checkpoint.size_bytes != len(payload):
        raise KBPurgePending("legacy_extraction_parser_output_changed_cancel_before_retry")
    await get_s3_service(tenant).upload_bytes_if_absent(
        payload,
        checkpoint.object_key,
        content_type="text/plain; charset=utf-8",
        expected_kb_created_at=snapshot.kb_created_at,
    )
    # An immutable concurrent winner is accepted only after verifying the admitted exact bytes.
    await read_kb_source_object(
        tenant_id=tenant,
        kb_id=snapshot.kb_id,
        document_id=snapshot.document_id,
        s3_key=checkpoint.object_key,
        max_bytes=MAX_BYTES,
        expected_size_bytes=checkpoint.size_bytes,
        expected_checksum_sha256=checkpoint.checksum_sha256,
    )
    await _require_settled_upload(ownership.job_id, checkpoint.object_key)
    await _finish(ownership, snapshot, checkpoint)


async def process_legacy_extraction_job(*, job_id: str, request_payload: dict[str, Any], tenant_id: str) -> None:
    del request_payload  # Durable item and current tenant, rather than an unfenced payload, own publication.
    if tenant_id != require_resolved_tenant_name():
        raise ValueError("Legacy extraction tenant differs from the active database")
    async with tenant_write_scope(None) as session:
        metadata = await session.scalar(
            sa.text("SELECT metadata FROM batch_jobs WHERE id=:id FOR UPDATE"), {"id": job_id}
        )
        if metadata is None:
            return
        if metadata.get("operation") != OPERATION:
            raise ValueError("Legacy extraction job has a different operation")
        ownership = await claim_job_in_session(session, job_id)
    if ownership is None:
        return
    try:
        with job_claim_scope(ownership):
            await run_with_processing_lease(_run(ownership, tenant_id), ownership)
    except BatchJobClaimLost:
        return
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001 - preserve planned object work and expose a content-free retry reason
        logger.warning("Legacy extraction backfill failed", event="kb.legacy_extraction_failed", exc_info=True)
        code = (
            str(error) if isinstance(error, KBPurgePending) else f"legacy_extraction_unavailable:{type(error).__name__}"
        )
        await defer_processing_job(ownership, code, delay_seconds=2 ** min(ownership.generation, 10))
