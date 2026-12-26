"""A 204 logical deletion must never lose physical cleanup or overtake a live/crashed storage writer."""

import asyncio
from datetime import timedelta
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from botocore.exceptions import ClientError
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from agentflow_core.batch.job_cancellation import mark_cancelled
from agentflow_core.batch.job_store import BatchJobDeletionConflict, delete_job, get_status
from agentflow_core.batch.kb_purge import process_kb_purge_job
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.migration_models import (
    KnowledgeBaseDeletion,
    KnowledgeBaseModel,
    KnowledgeBaseStorageWrite,
)
from agentflow_core.domain_errors import SourceGenerationConflict
from agentflow_core.knowledge.kb_purge_recovery import OrphanVerification, inventory_kb_purge, reconcile_kb_purge
from agentflow_core.knowledge_bases.kb_lifecycle import _delete_kb_database_state, delete_kb_resources_by_identity
from agentflow_core.storage.kb_storage_writes import begin_kb_storage_write, settle_kb_storage_write

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
def physical_store(monkeypatch):
    store = SimpleNamespace(purge_kb_files=AsyncMock())
    monkeypatch.setattr("agentflow_core.storage.s3_service.get_s3_service", lambda _tenant: store)
    monkeypatch.setattr("agentflow_core.batch.kb_purge.get_s3_service", lambda _tenant: store)
    monkeypatch.setattr("agentflow_core.batch.kb_object_purge.get_s3_service", lambda _tenant: store)
    monkeypatch.setattr("agentflow_core.batch.kb_purge.cleanup_kb_data", AsyncMock())
    monkeypatch.setattr("agentflow_core.batch.kb_purge.cleanup_legacy_kb_source_paths", lambda **_kwargs: True)
    return store


async def _receipt(deletion_id):
    async with get_async_session() as session:
        return await session.get(KnowledgeBaseDeletion, UUID(deletion_id))


async def _run(deletion_id, tenant):
    receipt = await _receipt(deletion_id)
    # The real poller waits until run_after; tests explicitly make a retry eligible without sleeping.
    async with get_async_session() as session:
        await session.execute(sa.text("UPDATE batch_jobs SET run_after=NULL WHERE id=:id"), {"id": receipt.job_id})
        await session.commit()
    await process_kb_purge_job(job_id=receipt.job_id, request_payload={"deletion_id": deletion_id}, tenant_id=tenant)


async def test_logical_delete_waits_for_write_then_purges_without_holding_a_connection(
    source_kb, processing_tenant, physical_store
):
    kb, _ = source_kb
    ticket = await begin_kb_storage_write(
        processing_tenant, f"knowledge_bases/{kb.id}/owned.txt", expected_created_at=kb.created_at
    )
    result = await delete_kb_resources_by_identity(kb_id=kb.id, kb_name=kb.name, wait_for_purge=False)
    assert not result.verified
    receipt = await _receipt(result.deletion_id)
    assert receipt.completed_at is None
    async with get_async_session() as session:
        assert await session.get(KnowledgeBaseModel, UUID(kb.id)) is None
    assert await mark_cancelled(receipt.job_id) is False
    with pytest.raises(BatchJobDeletionConflict, match="Cancel the batch"):
        await delete_job(receipt.job_id)
    with pytest.raises(DBAPIError):
        async with get_async_session() as session:
            session.add(KnowledgeBaseModel(id=UUID(kb.id), name="premature reuse", config={}))
            await session.commit()
    with pytest.raises(SourceGenerationConflict, match="removed before its storage write"):
        await begin_kb_storage_write(processing_tenant, f"knowledge_bases/{kb.id}/late.txt")
    await _run(result.deletion_id, processing_tenant)
    assert (await _receipt(result.deletion_id)).last_error_code == "storage_writes_unsettled"
    physical_store.purge_kb_files.assert_not_awaited()
    await settle_kb_storage_write(ticket)
    db = await get_database()

    async def purge(kb_id):
        assert kb_id == kb.id
        assert db.engine.pool.checkedout() == 0
        async with get_async_session() as session:
            operations = (await session.execute(sa.select(KnowledgeBaseStorageWrite.operation))).scalars().all()
            assert operations == ["purge"]

    physical_store.purge_kb_files.side_effect = purge
    await _run(result.deletion_id, processing_tenant)
    receipt = await _receipt(result.deletion_id)
    assert receipt.completed_at is not None
    assert receipt.source_paths == [] and receipt.kb_name is None and receipt.last_error_code is None
    assert (await get_status(receipt.job_id))["status"] == "completed"
    async with get_async_session() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(KnowledgeBaseStorageWrite)) == 0
    # Old runtime objects cannot write after a completed purge and an authorized same-ID recreation.
    async with get_async_session() as session:
        session.add(KnowledgeBaseModel(id=UUID(kb.id), name="new incarnation", config={}))
        await session.commit()
    with pytest.raises(SourceGenerationConflict, match="incarnation changed"):
        await begin_kb_storage_write(
            processing_tenant, f"knowledge_bases/{kb.id}/stale.txt", expected_created_at=kb.created_at
        )


async def test_logical_delete_rolls_back_receipt_and_job_when_access_cleanup_fails(source_kb, monkeypatch):
    kb, _ = source_kb
    monkeypatch.setattr(
        "agentflow_core.knowledge_bases.kb_lifecycle.sync_agent_tool_requirements",
        AsyncMock(side_effect=RuntimeError("capability write failed")),
    )
    with pytest.raises(RuntimeError, match="capability write failed"):
        await _delete_kb_database_state(kb.id, kb.name)
    async with get_async_session() as session:
        assert await session.get(KnowledgeBaseModel, UUID(kb.id)) is not None
        assert await session.scalar(sa.select(sa.func.count()).select_from(KnowledgeBaseDeletion)) == 0
        assert (
            await session.scalar(sa.text("SELECT count(*) FROM batch_jobs WHERE metadata->>'operation'='kb_purge'"))
            == 0
        )


async def test_storage_failure_is_retryable_and_does_not_claim_physical_completion(
    source_kb, processing_tenant, physical_store
):
    kb, _ = source_kb
    physical_store.purge_kb_files.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "ListObjectVersions")
    result = await delete_kb_resources_by_identity(kb_id=kb.id, kb_name=kb.name)
    assert not result.verified
    receipt = await _receipt(result.deletion_id)
    assert receipt.completed_at is None and receipt.last_error_code == "purge_unavailable:ClientError"
    assert (await get_status(receipt.job_id))["status"] == "queued"
    async with get_async_session() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(KnowledgeBaseStorageWrite)) == 0
    physical_store.purge_kb_files.side_effect = None
    await _run(result.deletion_id, processing_tenant)
    assert (await _receipt(result.deletion_id)).completed_at is not None


async def test_process_crash_leaves_pending_receipt_until_exact_external_verification(
    source_kb, processing_tenant, physical_store
):
    kb, _ = source_kb
    script = """
import asyncio, os, sys
from agentflow_core.database.connection import tenant_context
from agentflow_core.storage.kb_storage_writes import begin_kb_storage_write
async def run():
    async with tenant_context(sys.argv[1]):
        await begin_kb_storage_write(sys.argv[1], sys.argv[2])
asyncio.run(run())
os._exit(0)
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        processing_tenant,
        f"knowledge_bases/{kb.id}/unsettled-private-name.txt",
        env=os.environ.copy(),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, errors = await asyncio.wait_for(process.communicate(), timeout=30)
    assert process.returncode == 0, errors.decode()
    result = await delete_kb_resources_by_identity(kb_id=kb.id, kb_name=kb.name)
    assert not result.verified
    # Age never proves storage completion: a long-retained intent remains blocking.
    async with get_async_session() as session:
        await session.execute(
            sa.update(KnowledgeBaseStorageWrite).values(created_at=sa.func.now() - timedelta(days=365))
        )
        await session.commit()
    await _run(result.deletion_id, processing_tenant)
    inventory = await inventory_kb_purge(UUID(result.deletion_id))
    physical_store.purge_kb_files.assert_not_awaited()
    assert inventory["last_error_code"] == "storage_writes_unsettled"
    assert len(inventory["pending_operations"]) == 1
    assert "unsettled-private-name" not in json.dumps(inventory)
    writer = inventory["pending_operations"][0]["writer_process_id"]
    proof = OrphanVerification(
        tenant=processing_tenant,
        deletion_id=UUID(result.deletion_id),
        inventory_sha256=inventory["inventory_sha256"],
        writers=[{"writer_process_id": writer, "stop_drain_receipt_sha256": "a" * 64}],
        storage_requests_quiescent=True,
        storage_quiescence_receipt_sha256="b" * 64,
        operator_record_sha256="c" * 64,
    )
    with pytest.raises(ValueError, match="tenant differs"):
        await reconcile_kb_purge(proof.model_copy(update={"tenant": "other-tenant"}))
    with pytest.raises(ValueError, match="inventory changed"):
        await reconcile_kb_purge(proof.model_copy(update={"inventory_sha256": "0" * 64}))
    with pytest.raises(ValueError, match="every distinct writer"):
        await reconcile_kb_purge(proof.model_copy(update={"writers": []}))
    reconciled = await reconcile_kb_purge(proof)
    assert reconciled["pending_operations"] == []
    assert (await _receipt(result.deletion_id)).orphan_verification_digest is not None
    await _run(result.deletion_id, processing_tenant)
    assert (await _receipt(result.deletion_id)).completed_at is not None


async def test_cancelled_sdk_upload_settles_only_after_its_thread_cannot_write(
    source_kb, processing_tenant, physical_store
):
    import threading

    from agentflow_core.storage.s3_service import S3Service

    kb, _ = source_kb
    entered, release = threading.Event(), threading.Event()
    stored = []

    class SDK:
        def upload_fileobj(self, file, bucket, key, **kwargs):
            entered.set()
            assert release.wait(10)
            stored.append(key)

    storage = S3Service(processing_tenant)
    storage.s3_client = SDK()
    upload = asyncio.create_task(
        storage.upload_bytes(
            b"ordinary source", "knowledge_bases", kb.id, "owned.txt", expected_kb_created_at=kb.created_at
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        upload.cancel()
        result = await delete_kb_resources_by_identity(kb_id=kb.id, kb_name=kb.name)
        assert not result.verified and not upload.done() and stored == []
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await upload
        assert stored == [f"knowledge_bases/{kb.id}/owned.txt"]
        await _run(result.deletion_id, processing_tenant)
        assert (await _receipt(result.deletion_id)).completed_at is not None
    finally:
        release.set()
        await asyncio.gather(upload, return_exceptions=True)


async def test_deletion_status_is_tenant_bound_and_exposes_only_requester_or_signed_admin_metadata(
    source_kb, processing_tenant, physical_store
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints.knowledge_bases import router
    from agentflow_core.app.middleware.auth import get_current_user
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

    kb, _ = source_kb
    owner = canonical_test_user_id("purge-owner")
    result = await delete_kb_resources_by_identity(
        kb_id=kb.id, kb_name=kb.name, requested_by_user_id=owner, wait_for_purge=False
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for user_id, scopes, tenant, expected in (
            (owner, (), processing_tenant, 200),
            (canonical_test_user_id("purge-other"), (), processing_tenant, 404),
            (canonical_test_user_id("purge-admin"), ("agentflow:admin",), processing_tenant, 200),
            (owner, ("agentflow:admin",), "other-tenant", 403),
        ):
            principal = authenticated_principal_fixture(
                user_id=user_id, email="fixture@example.test", tenant_name=tenant, token_scopes=scopes
            )
            app.dependency_overrides[get_current_user] = lambda principal=principal: principal
            response = await client.get(f"/knowledge-bases/deletions/{result.deletion_id}")
            assert response.status_code == expected, response.text
            if expected == 200:
                assert set(response.json()) == {
                    "deletion_id",
                    "knowledge_base_id",
                    "created_at",
                    "completed_at",
                    "attempts",
                    "pending_storage_operations",
                    "last_error_code",
                }
                assert response.json()["knowledge_base_id"] == kb.id
                assert response.json()["completed_at"] is None


async def test_additive_purge_migration_preserves_populated_kb_and_refuses_pending_downgrade(processing_tenant):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    revision = importlib.import_module("agentflow_core.migrations.versions.0389_knowledge_base_purge_receipts")
    db = await get_database()
    kb_id, receipt_id = uuid4(), uuid4()

    def migrate(connection, operation):
        with Operations.context(MigrationContext.configure(connection)):
            operation()

    # This test owns its entire disposable tenant. Exercise 0389's operations around populated prior-schema data.
    async with db.engine.begin() as connection:
        await connection.run_sync(migrate, revision.downgrade)
    async with get_async_session() as session:
        session.add(
            KnowledgeBaseModel(id=kb_id, name="preserved existing document catalog", config={"source_paths": []})
        )
        await session.commit()
    async with db.engine.begin() as connection:
        await connection.run_sync(migrate, revision.upgrade)
    async with get_async_session() as session:
        assert (await session.get(KnowledgeBaseModel, kb_id)).name == "preserved existing document catalog"
        session.add(KnowledgeBaseDeletion(id=receipt_id, kb_id=kb_id, kb_name="retained purge", source_paths=[]))
        await session.commit()
    with pytest.raises(RuntimeError, match="Complete pending knowledge-base purges"):
        async with db.engine.begin() as connection:
            await connection.run_sync(migrate, revision.downgrade)
    async with get_async_session() as session:
        assert await session.get(KnowledgeBaseDeletion, receipt_id) is not None
        assert await session.get(KnowledgeBaseModel, kb_id) is not None
        await session.execute(
            sa.update(KnowledgeBaseDeletion)
            .where(KnowledgeBaseDeletion.id == receipt_id)
            .values(completed_at=sa.func.now())
        )
        await session.commit()
    async with db.engine.begin() as connection:
        await connection.run_sync(migrate, revision.downgrade)
        await connection.run_sync(migrate, revision.upgrade)
    async with get_async_session() as session:
        assert (await session.get(KnowledgeBaseModel, kb_id)).name == "preserved existing document catalog"
