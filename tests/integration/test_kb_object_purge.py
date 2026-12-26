"""Retiring source evidence commits retryable object cleanup without deleting live or newly uploaded data."""

import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from botocore.exceptions import ClientError
import pytest
import sqlalchemy as sa

from agentflow_core.batch.job_cancellation import mark_cancelled
from agentflow_core.batch.job_store import BatchJobDeletionConflict, delete_job, recover_stale_batch_jobs
from agentflow_core.batch.kb_object_purge import process_kb_object_purge_job
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.migration_models import KnowledgeBaseObjectDeletion, KnowledgeBaseStorageWrite
from agentflow_core.domain_errors import SourceGenerationConflict
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.kb_purge_recovery import OrphanVerification, inventory_kb_purge, reconcile_kb_purge
from agentflow_core.knowledge.source_files import SourceFileInput, register_source_files_in_session
from agentflow_core.knowledge.vectordb.pgvector_db import DocumentChunkBatch
from agentflow_core.storage.kb_storage_writes import begin_kb_storage_write, settle_kb_storage_write

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


def _batch(kb, name, *, key=None, version=None):
    return DocumentChunkBatch(
        document_id=name,
        chunks=[Document(id=name + "-chunk", content=name, metadata={})],
        embeddings=[[0.1] * 1536],
        source_file=name + ".txt",
        s3_key=key or f"knowledge_bases/{kb.id}/{name}.txt",
        file_hash="a" * 64,
        source_version=version,
    )


async def _receipt(deletion_id):
    async with get_async_session() as session:
        return await session.get(KnowledgeBaseObjectDeletion, UUID(str(deletion_id)))


async def _run(deletion_id, tenant):
    receipt = await _receipt(deletion_id)
    async with get_async_session() as session:
        await session.execute(sa.text("UPDATE batch_jobs SET run_after=NULL WHERE id=:id"), {"id": receipt.job_id})
        await session.commit()
    await process_kb_object_purge_job(
        job_id=receipt.job_id,
        request_payload={"deletion_id": str(deletion_id)},
        tenant_id=tenant,
    )


async def test_retirement_keeps_retry_receipt_fences_only_pending_keys_and_releases_completed_keys(
    source_kb, processing_tenant, monkeypatch
):
    kb, database = source_kb
    key = f"knowledge_bases/{kb.id}/retained.txt"
    source = SourceFileInput(document_id="retained", object_key=key, source_file="retained.txt")
    async with get_async_session() as session:
        [version] = await register_source_files_in_session(session, kb_id=UUID(kb.id), sources=[source], state="queued")
        await session.commit()
    await database.add_document_chunk_batches([_batch(kb, "retained", key=key, version=version)])
    removal = await database.retire_source(version=version)
    receipt = await _receipt(removal.deletion_id)
    assert removal.chunks_deleted == 1 and receipt.object_keys == [key] and receipt.completed_at is None
    assert await database.get_document_info("retained") is None
    assert await mark_cancelled(receipt.job_id) is False
    with pytest.raises(BatchJobDeletionConflict):
        await delete_job(receipt.job_id)
    with pytest.raises(SourceGenerationConflict, match="cleanup is pending"):
        await begin_kb_storage_write(processing_tenant, key)
    with pytest.raises(SourceGenerationConflict, match="cleanup is pending"):
        await database.add_document_chunk_batches([_batch(kb, "republication", key=key)])
    allowed = await begin_kb_storage_write(processing_tenant, f"knowledge_bases/{kb.id}/new-upload.txt")
    await settle_kb_storage_write(allowed)
    # A textual prefix is not a derivative identity: this neighboring key remains writable.
    neighbor = await begin_kb_storage_write(processing_tenant, key + ".independent.txt")
    await settle_kb_storage_write(neighbor)
    storage = SimpleNamespace(
        purge_kb_object_keys=AsyncMock(
            side_effect=ClientError({"Error": {"Code": "AccessDenied", "Message": "Fixture"}}, "DeleteObjects")
        )
    )
    monkeypatch.setattr("agentflow_core.storage.s3_service.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr("agentflow_core.batch.kb_object_purge.get_s3_service", lambda _tenant: storage)
    await _run(removal.deletion_id, processing_tenant)
    assert (await _receipt(removal.deletion_id)).completed_at is None
    assert (await _receipt(removal.deletion_id)).last_error_code == "object_purge_unavailable:ClientError"
    db = await get_database()

    async def purge(kb_id, keys):
        assert kb_id == kb.id and keys == [key]
        assert db.engine.pool.checkedout() == 0
        async with get_async_session() as session:
            assert list(await session.scalars(sa.select(KnowledgeBaseStorageWrite.operation))) == ["purge"]

    storage.purge_kb_object_keys.side_effect = purge
    from agentflow_core.workers.batch_capacity import BatchJobBackgroundCapacity
    from agentflow_core.workers.batch_worker import BatchJobWorker

    async with get_async_session() as session:
        await session.execute(sa.text("UPDATE batch_jobs SET run_after=NULL WHERE id=:id"), {"id": receipt.job_id})
        await session.commit()
    worker = BatchJobWorker(processing_tenant, background_capacity=BatchJobBackgroundCapacity(1))
    try:
        await worker.poll()
        await asyncio.wait_for(asyncio.gather(*tuple(worker._async_job_tasks.values())), timeout=10)
    finally:
        await worker.shutdown_background_tasks()
    assert (await _receipt(removal.deletion_id)).completed_at is not None
    # Physical cleanup is finished: generic storage can reuse the exact key. Managed custody's existing
    # immutable object-key uniqueness is a separate contract and remains unchanged.
    allowed = await begin_kb_storage_write(processing_tenant, key)
    await settle_kb_storage_write(allowed)


async def test_rebuild_captures_legacy_keys_atomically_and_keeps_shared_live_original(source_kb, monkeypatch):
    from agentflow_core.knowledge import kb_object_purge

    kb, database = source_kb
    await database.add_document_chunk_batches([_batch(kb, "shared"), _batch(kb, "retired")])
    shared_key = f"knowledge_bases/{kb.id}/shared.txt"
    replacement = _batch(kb, "new-document", key=shared_key)
    create_job = kb_object_purge.create_maintenance_job_on_connection

    async def unavailable(*args, **kwargs):
        raise RuntimeError("Owned queue fixture unavailable")

    monkeypatch.setattr(kb_object_purge, "create_maintenance_job_on_connection", unavailable)
    with pytest.raises(RuntimeError, match="Owned queue"):
        await database.replace_all_document_chunks([replacement])
    assert {row["document_id"] for row in await database.list_documents()} == {"shared", "retired"}
    async with get_async_session() as session:
        assert list(await session.scalars(sa.select(KnowledgeBaseObjectDeletion))) == []
    monkeypatch.setattr(kb_object_purge, "create_maintenance_job_on_connection", create_job)
    await database.replace_all_document_chunks([replacement])
    assert {row["document_id"] for row in await database.list_documents()} == {"new-document"}
    async with get_async_session() as session:
        [receipt] = list(await session.scalars(sa.select(KnowledgeBaseObjectDeletion)))
        assert receipt.object_keys == [f"knowledge_bases/{kb.id}/retired.txt"]
        assert receipt.completed_at is None


async def test_crashed_object_purge_retains_intent_until_exact_operator_reconciliation(
    source_kb, processing_tenant, monkeypatch
):
    kb, database = source_kb
    await database.add_document_chunk_batches([_batch(kb, "retired")])
    await database.delete_document_chunks_many(["retired"])
    async with get_async_session() as session:
        [receipt] = list(await session.scalars(sa.select(KnowledgeBaseObjectDeletion)))
    script = """
import asyncio, os, sys
from agentflow_core.database.connection import tenant_context
import agentflow_core.batch.kb_object_purge as purge
class StoppedStorage:
    async def purge_kb_object_keys(self, *args):
        os._exit(0)
async def run():
    purge.get_s3_service = lambda tenant: StoppedStorage()
    async with tenant_context(sys.argv[1]):
        await purge.process_kb_object_purge_job(
            job_id=sys.argv[2], request_payload={"deletion_id":sys.argv[3]}, tenant_id=sys.argv[1])
asyncio.run(run())
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        processing_tenant,
        receipt.job_id,
        str(receipt.id),
        env=os.environ.copy(),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, errors = await asyncio.wait_for(process.communicate(), timeout=30)
    assert process.returncode == 0, errors.decode()
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET lease_expires_at=NOW()-INTERVAL '1 minute' WHERE id=:id"),
            {"id": receipt.job_id},
        )
        await session.commit()
    await recover_stale_batch_jobs()
    storage = SimpleNamespace(purge_kb_object_keys=AsyncMock())
    monkeypatch.setattr("agentflow_core.storage.s3_service.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr("agentflow_core.batch.kb_object_purge.get_s3_service", lambda _tenant: storage)
    await _run(receipt.id, processing_tenant)
    storage.purge_kb_object_keys.assert_not_awaited()
    inventory = await inventory_kb_purge(receipt.id, kind="objects")
    assert inventory["last_error_code"] == "storage_writes_unsettled"
    assert len(inventory["pending_operations"]) == 1
    assert "retired.txt" not in json.dumps(inventory)
    proof = OrphanVerification(
        tenant=processing_tenant,
        kind="objects",
        deletion_id=receipt.id,
        inventory_sha256=inventory["inventory_sha256"],
        writers=[
            {
                "writer_process_id": inventory["pending_operations"][0]["writer_process_id"],
                "stop_drain_receipt_sha256": "a" * 64,
            }
        ],
        storage_requests_quiescent=True,
        storage_quiescence_receipt_sha256="b" * 64,
        operator_record_sha256="c" * 64,
    )
    with pytest.raises(ValueError, match="inventory changed"):
        await reconcile_kb_purge(proof.model_copy(update={"inventory_sha256": "0" * 64}))
    assert (await reconcile_kb_purge(proof))["pending_operations"] == []
    await _run(receipt.id, processing_tenant)
    assert (await _receipt(receipt.id)).completed_at is not None


async def test_object_receipt_migration_preserves_populated_sources_and_refuses_pending_downgrade(source_kb):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    kb, database = source_kb
    await database.add_document_chunk_batches([_batch(kb, "preserved")])
    revision = importlib.import_module("agentflow_core.migrations.versions.0404_kb_object_deletion_receipts")
    db = await get_database()

    def migrate(connection, method):
        with Operations.context(MigrationContext.configure(connection)):
            method()

    async with db.engine.begin() as connection:
        await connection.run_sync(migrate, revision.downgrade)
        await connection.run_sync(migrate, revision.upgrade)
    assert (await database.get_document_info("preserved"))["chunk_count"] == 1
    await database.delete_document_chunks_many(["preserved"])
    with pytest.raises(RuntimeError, match="Complete pending object deletion"):
        async with db.engine.begin() as connection:
            await connection.run_sync(migrate, revision.downgrade)
    async with get_async_session() as session:
        [receipt] = list(await session.scalars(sa.select(KnowledgeBaseObjectDeletion)))
        assert receipt.object_keys == [f"knowledge_bases/{kb.id}/preserved.txt"]
        assert receipt.completed_at is None
