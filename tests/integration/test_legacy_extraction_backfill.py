"""Legacy extraction resumes through real job leases, PostgreSQL publication and the SDK boundary."""

import asyncio
import hashlib
import json
import os
import sys
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.batch import legacy_extraction_backfill as backfill
from agentflow_core.batch.job_cancellation import mark_cancelled
from agentflow_core.batch.job_store import BatchJobDeletionConflict, delete_job
from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.connection import get_async_session, tenant_context
from agentflow_core.database.migration_models import (
    Agent,
    AgentKnowledgeBases,
    KBDocumentModel,
    KnowledgeBaseObjectDeletion,
)
from agentflow_core.exceptions import ToolError
from agentflow_core.knowledge.kb_document_reader import read_kb_document_page
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.integration.tools.kb_files_world import in_memory_s3

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


async def _legacy(kb, *, document_id="legacy", chunks=2):
    payload = b"First retained line\nSecond retained line\nLast retained line"
    key = f"knowledge_bases/{kb.id}/{document_id}.txt"
    checksum = hashlib.sha256(payload).hexdigest()
    async with get_async_session() as session, session.begin():
        session.add_all(
            [
                KBDocumentModel(
                    embedding_model=DEFAULT_EMBEDDING_MODEL,
                    id=str(uuid4()),
                    kb_id=UUID(kb.id),
                    document_id=document_id,
                    chunk_index=index,
                    content=f"indexed chunk {index}",
                    source_file=f"{document_id}.txt",
                    s3_key=key,
                    file_hash=checksum,
                    chunk_metadata={"kb_cache_fingerprint": "b" * 64},
                    kb_cache_fingerprint="b" * 64,
                )
                for index in range(chunks)
            ]
        )
    return payload, key


async def _due(job_id):
    async with get_async_session() as session, session.begin():
        await session.execute(sa.text("UPDATE batch_jobs SET run_after=NULL WHERE id=:id"), {"id": job_id})


async def _run(job_id, tenant):
    await _due(job_id)
    await backfill.process_legacy_extraction_job(job_id=job_id, request_payload={}, tenant_id=tenant)


async def test_durable_backfill_resumes_uploaded_checkpoint_without_reparse_and_preserves_authorization(
    source_kb, processing_tenant, monkeypatch, tmp_path
):
    kb, _database = source_kb
    payload, key = await _legacy(kb)
    owner, agent_id = canonical_test_user_id("legacy-backfill-owner"), str(uuid4())
    async with get_async_session() as session, session.begin():
        session.add(Agent(id=agent_id, name=f"BackfillAgent-{agent_id}", is_system_agent=False))
        await session.flush()
        session.add(AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=UUID(kb.id)))
        await session.execute(
            sa.text("UPDATE knowledge_bases SET created_by_user_id=:owner WHERE id=:id"),
            {"owner": owner, "id": UUID(kb.id)},
        )
    try:
        with in_memory_s3(processing_tenant) as storage:
            storage.objects["/" + key] = payload
            inventory = await backfill.inventory_legacy_extractions(kb.id)
            assert inventory["counts"] == {"eligible": 1}
            assert key not in json.dumps(inventory) and payload.decode() not in json.dumps(inventory)
            job = await backfill.enqueue_legacy_extraction(kb.id, "legacy")
            assert await backfill.enqueue_legacy_extraction(kb.id, "legacy") == job
            assert await mark_cancelled(job) is False
            with pytest.raises(BatchJobDeletionConflict):
                await delete_job(job)
            output = tmp_path / "retained-extraction.txt"
            script = """
import asyncio, os, sys
from pathlib import Path
import sqlalchemy as sa
from agentflow_core.database.connection import tenant_context, get_async_session
from agentflow_core.batch import legacy_extraction_backfill as backfill
from tests.integration.tools.kb_files_world import in_memory_s3
async def run():
    async with tenant_context(sys.argv[1]):
        async with get_async_session() as session:
            item = await session.scalar(sa.text("SELECT item_data FROM batch_job_items WHERE job_id=:id"),
                                        {"id":sys.argv[2]})
        with in_memory_s3(sys.argv[1]) as storage:
            storage.objects["/"+item["original_key"]] = (
                b"First retained line\\nSecond retained line\\nLast retained line")
            async def stop_before_publication(ownership, snapshot, reference, **kwargs):
                assert storage.operations["PutObject"] == 1
                Path(sys.argv[3]).write_bytes(storage.objects["/"+reference.object_key])
                os._exit(53)
            backfill._finish = stop_before_publication
            await backfill.process_legacy_extraction_job(job_id=sys.argv[2],request_payload={},tenant_id=sys.argv[1])
asyncio.run(run())
"""
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                script,
                processing_tenant,
                job,
                str(output),
                env=os.environ.copy(),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, errors = await asyncio.wait_for(child.communicate(), timeout=30)
            assert child.returncode == 53, errors.decode()
            assert output.read_bytes() == payload
            calls = 0
            extract = backfill.extract_file_bytes

            async def counted_extract(*args, **kwargs):
                nonlocal calls
                calls += 1
                return await extract(*args, **kwargs)

            monkeypatch.setattr(backfill, "extract_file_bytes", counted_extract)
            state = await backfill.legacy_extraction_status(job)
            assert state["stage"] == "checkpointed" and state["pending_storage_writes"] == 0
            assert "object_key" not in json.dumps(state)
            async with get_async_session() as session:
                raw = await session.scalar(sa.text("SELECT result FROM batch_job_items WHERE job_id=:id"), {"id": job})
                assert (
                    await session.scalar(
                        sa.text(
                            "SELECT COUNT(*) FROM kb_documents WHERE kb_id=:id AND chunk_metadata ? 'kb_source_text'"
                        ),
                        {"id": UUID(kb.id)},
                    )
                    == 0
                )
            storage.objects["/" + raw["object_key"]] = output.read_bytes()
            # Simulate the existing worker stale-lease recovery, preserving the durable item checkpoint.
            from agentflow_core.batch.job_store import recover_stale_batch_jobs

            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text(
                        "UPDATE batch_jobs SET lease_expires_at=NOW()-INTERVAL '1 hour', "
                        "heartbeat_at=NOW()-INTERVAL '1 hour' WHERE id=:id"
                    ),
                    {"id": job},
                )
            assert await recover_stale_batch_jobs() >= 1
            await _run(job, processing_tenant)
            assert calls == 0 and storage.operations["PutObject"] == 0
            assert (await backfill.legacy_extraction_status(job))["stage"] == "published"
            set_full_context_fixture(None, processing_tenant, owner, agent_id=agent_id)
            first = await read_kb_document_page(f"kb://{kb.id}/legacy", max_lines=1, start_line=1)
            last = await read_kb_document_page(f"kb://{kb.id}/legacy", max_lines=1, start_line=3)
            assert "First retained line" in first and "Last retained line" in last
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE agent_knowledge_bases SET archived_at = now() WHERE agent_id=:id"), {"id": agent_id}
                )
            reads = storage.reads()
            with pytest.raises(ToolError) as error:
                await read_kb_document_page(f"kb://{kb.id}/legacy", max_lines=1, start_line=1)
            assert error.value.error_type == "NOT_FOUND" and storage.reads() == reads
    finally:
        clear_context()
        async with tenant_context(processing_tenant), get_async_session() as session, session.begin():
            await session.execute(sa.text("DELETE FROM agents WHERE id=:id"), {"id": agent_id})


async def test_stale_and_cancelled_backfill_hands_planned_objects_to_durable_cleanup(
    source_kb, processing_tenant, monkeypatch
):
    kb, database = source_kb
    payload, key = await _legacy(kb)
    with in_memory_s3(processing_tenant) as storage:
        storage.objects["/" + key] = payload
        job = await backfill.enqueue_legacy_extraction(kb.id, "legacy")
        read_object = backfill.read_kb_source_object

        def before_publication(action):
            """Run ``action`` once the job has verified its uploaded extraction, before it publishes it."""

            async def verified_read(*args, **kwargs):
                result = await read_object(*args, **kwargs)
                if "extracted-backfill-" in kwargs["s3_key"]:
                    await action()
                return result

            return verified_read

        async def change_source():
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE kb_documents SET file_hash=:sha WHERE kb_id=:id"),
                    {"sha": "c" * 64, "id": UUID(kb.id)},
                )

        monkeypatch.setattr(backfill, "read_kb_source_object", before_publication(change_source))
        await _run(job, processing_tenant)
        status = await backfill.legacy_extraction_status(job)
        assert status["stage"] == "superseded" and len(status["cleanup_receipt_ids"]) == 1
        async with get_async_session() as session:
            receipt = await session.get(KnowledgeBaseObjectDeletion, UUID(status["cleanup_receipt_ids"][0]))
            assert key not in receipt.object_keys
            assert len(receipt.object_keys) == 1 and receipt.object_keys[0] in {
                path.lstrip("/") for path in storage.objects
            }
            assert (
                await session.scalar(
                    sa.text("SELECT COUNT(*) FROM kb_documents WHERE kb_id=:id AND chunk_metadata ? 'kb_source_text'"),
                    {"id": UUID(kb.id)},
                )
                == 0
            )
        # A separate user cancellation follows the same handoff, even after a known completed PUT.
        payload2, key2 = await _legacy(kb, document_id="cancel-me")
        storage.objects["/" + key2] = payload2
        cancel_job = await backfill.enqueue_legacy_extraction(kb.id, "cancel-me")

        async def cancel():
            await backfill.request_legacy_extraction_cancel(cancel_job, kb_id=kb.id)

        monkeypatch.setattr(backfill, "read_kb_source_object", before_publication(cancel))
        await _run(cancel_job, processing_tenant)
        status = await backfill.legacy_extraction_status(cancel_job)
        assert status["stage"] == "cancelled" and len(status["cleanup_receipt_ids"]) == 1
        assert storage.objects["/" + key2] == payload2


async def test_worker_dispatch_and_removal_preserve_shared_extracted_objects(source_kb, processing_tenant):
    from agentflow_core.workers.batch_capacity import BatchJobBackgroundCapacity
    from agentflow_core.workers.batch_worker import BatchJobWorker

    kb, database = source_kb
    payload, key = await _legacy(kb)
    with in_memory_s3(processing_tenant) as storage:
        storage.objects["/" + key] = payload
        job = await backfill.enqueue_legacy_extraction(kb.id, "legacy")
        worker = BatchJobWorker(processing_tenant, background_capacity=BatchJobBackgroundCapacity(1))
        try:
            await worker.poll()
            await asyncio.wait_for(asyncio.gather(*tuple(worker._async_job_tasks.values())), timeout=10)
        finally:
            await worker.shutdown_background_tasks()
        assert (await backfill.legacy_extraction_status(job))["stage"] == "published"
        async with get_async_session() as session:
            reference = await session.scalar(
                sa.text("SELECT chunk_metadata->'kb_source_text' FROM kb_documents WHERE kb_id=:id LIMIT 1"),
                {"id": UUID(kb.id)},
            )
        await _legacy(kb, document_id="shared")
        shared = {**reference, "document_id": "shared", "original_key": f"knowledge_bases/{kb.id}/shared.txt"}
        async with get_async_session() as session, session.begin():
            await session.execute(
                sa.text(
                    "UPDATE kb_documents SET chunk_metadata=chunk_metadata || CAST(:metadata AS jsonb) "
                    "WHERE kb_id=:id AND document_id='shared'"
                ),
                {"id": UUID(kb.id), "metadata": json.dumps({"kb_source_text": shared})},
            )
        await database.delete_document_chunks_many(["legacy"])
        async with get_async_session() as session:
            receipts = list(
                await session.scalars(
                    sa.select(KnowledgeBaseObjectDeletion).where(KnowledgeBaseObjectDeletion.kb_id == UUID(kb.id))
                )
            )
            assert len(receipts) == 1 and receipts[0].object_keys == [key]
        assert storage.objects["/" + reference["object_key"]] == payload
        await database.delete_document_chunks_many(["shared"])
        async with get_async_session() as session:
            receipts = list(
                await session.scalars(
                    sa.select(KnowledgeBaseObjectDeletion).where(KnowledgeBaseObjectDeletion.kb_id == UUID(kb.id))
                )
            )
            assert {item for receipt in receipts for item in receipt.object_keys} == {
                key,
                shared["original_key"],
                reference["object_key"],
            }

        # A full rebuild must retire extraction derivatives too, before old metadata disappears.
        await _legacy(kb, document_id="rebuild-old")
        old = {
            **reference,
            "document_id": "rebuild-old",
            "original_key": f"knowledge_bases/{kb.id}/rebuild-old.txt",
            "object_key": f"knowledge_bases/{kb.id}/rebuild-extracted.txt",
        }
        async with get_async_session() as session, session.begin():
            await session.execute(
                sa.text(
                    "UPDATE kb_documents SET chunk_metadata=chunk_metadata || CAST(:metadata AS jsonb) "
                    "WHERE kb_id=:id AND document_id='rebuild-old'"
                ),
                {"id": UUID(kb.id), "metadata": json.dumps({"kb_source_text": old})},
            )
        from agentflow_core.knowledge.base import Document
        from agentflow_core.knowledge.vectordb.pgvector_db import DocumentChunkBatch

        replacement_key = f"knowledge_bases/{kb.id}/replacement.txt"
        await database.replace_all_document_chunks(
            [
                DocumentChunkBatch(
                    document_id="replacement",
                    chunks=[Document(id=str(uuid4()), content="new indexed chunk", metadata={})],
                    embeddings=[[0.1] * 1536],
                    source_file="replacement.txt",
                    s3_key=replacement_key,
                    file_hash="d" * 64,
                )
            ]
        )
        async with get_async_session() as session:
            receipts = list(
                await session.scalars(
                    sa.select(KnowledgeBaseObjectDeletion).where(KnowledgeBaseObjectDeletion.kb_id == UUID(kb.id))
                )
            )
            retired = {item for receipt in receipts for item in receipt.object_keys}
            assert {old["original_key"], old["object_key"]} <= retired
            assert replacement_key not in retired

        # The managed-custody retirement path has a distinct SQL mutation and must retain derivatives as well.
        from agentflow_core.knowledge.source_files import SourceFileInput, register_source_files_in_session

        managed_key = f"knowledge_bases/{kb.id}/managed.txt"
        async with get_async_session() as session:
            [version] = await register_source_files_in_session(
                session,
                kb_id=UUID(kb.id),
                sources=[
                    SourceFileInput(
                        document_id="managed",
                        object_key=managed_key,
                        source_file="managed.txt",
                        checksum_sha256=reference["original_sha256"],
                    )
                ],
                state="uploaded",
            )
            fingerprint = await session.scalar(
                sa.text("SELECT processing_fingerprint FROM kb_source_files WHERE kb_id=:id AND document_id='managed'"),
                {"id": UUID(kb.id)},
            )
            await session.commit()
        managed = {
            **reference,
            "document_id": "managed",
            "original_key": managed_key,
            "processing_fingerprint": fingerprint,
            "object_key": f"knowledge_bases/{kb.id}/managed-extracted.txt",
        }
        await database.add_document_chunk_batches(
            [
                DocumentChunkBatch(
                    document_id="managed",
                    chunks=[
                        Document(
                            id=str(uuid4()),
                            content="managed indexed chunk",
                            metadata={"kb_cache_fingerprint": fingerprint, "kb_source_text": managed},
                        )
                    ],
                    embeddings=[[0.1] * 1536],
                    source_file="managed.txt",
                    s3_key=managed_key,
                    file_hash=reference["original_sha256"],
                    source_version=version,
                )
            ]
        )
        removal = await database.retire_source(version=version)
        async with get_async_session() as session:
            receipt = await session.get(KnowledgeBaseObjectDeletion, removal.deletion_id)
            assert set(receipt.object_keys) == {managed_key, managed["object_key"]}
        assert removal.chunks_deleted == 1 and removal.object_key == managed_key


async def test_unverified_inventory_refuses_work_and_uncertain_upload_requires_cleanup(
    source_kb, processing_tenant, monkeypatch
):
    from agentflow_core.knowledge.kb_purge_recovery import inventory_kb_purge
    from agentflow_core.storage.kb_storage_writes import begin_kb_storage_write, settle_kb_storage_write
    from agentflow_core.storage.s3_service import get_s3_service

    kb, _database = source_kb
    payload, key = await _legacy(kb)
    await _legacy(kb, document_id="unverified")
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE kb_documents SET file_hash='historical-md5',chunk_metadata='{}'::jsonb "
                "WHERE kb_id=:id AND document_id='unverified'"
            ),
            {"id": UUID(kb.id)},
        )
    inventory = await backfill.inventory_legacy_extractions(kb.id)
    assert inventory["counts"] == {"eligible": 1, "unverified_identity": 1}
    with pytest.raises(ValueError, match="eligible verified"):
        await backfill.enqueue_legacy_extraction(kb.id, "unverified")
    with in_memory_s3(processing_tenant) as storage:
        storage.objects["/" + key] = payload
        job = await backfill.enqueue_legacy_extraction(kb.id, "legacy")
        service = get_s3_service(processing_tenant)
        upload = service.upload_bytes_if_absent
        orphan = None

        async def upload_with_uncertain_prior_writer(content, object_key, **kwargs):
            nonlocal orphan
            result = await upload(content, object_key, **kwargs)
            # A stopped SDK writer's journal remains independent of a newer processing claim.
            orphan = await begin_kb_storage_write(
                processing_tenant, object_key, expected_created_at=kwargs["expected_kb_created_at"]
            )
            return result

        monkeypatch.setattr(service, "upload_bytes_if_absent", upload_with_uncertain_prior_writer)
        await _run(job, processing_tenant)
        status = await backfill.legacy_extraction_status(job)
        assert status["status"] == "queued" and status["pending_storage_writes"] == 1
        assert status["error_code"] == "legacy_extraction_upload_outcome_unknown_cancel_and_reconcile"
        await backfill.request_legacy_extraction_cancel(job, kb_id=kb.id)
        await _run(job, processing_tenant)
        status = await backfill.legacy_extraction_status(job)
        assert status["stage"] == "cancelled" and len(status["cleanup_receipt_ids"]) == 1
        receipt = await inventory_kb_purge(UUID(status["cleanup_receipt_ids"][0]), kind="objects")
        assert receipt["pending_operations"]
        assert key not in json.dumps(receipt) and payload.decode() not in json.dumps(receipt)
        with pytest.raises(BatchJobDeletionConflict, match="operator cleanup"):
            await delete_job(job)
        # Known fixture completion settles only this exact ticket; operator orphan recovery remains proof-bound.
        await settle_kb_storage_write(orphan)


async def test_operator_page_admission_is_bounded_atomic_and_concurrently_idempotent(
    source_kb, processing_tenant, monkeypatch
):
    from types import SimpleNamespace

    from agentflow_core.scripts.backfill_kb_extractions import run

    kb, _database = source_kb
    for document in ("a-retained", "b-retained", "c-retained", "d-unverified"):
        await _legacy(kb, document_id=document)
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text("UPDATE kb_documents SET file_hash='legacy-hash' WHERE kb_id=:kb AND document_id='d-unverified'"),
            {"kb": UUID(kb.id)},
        )
    args = SimpleNamespace(
        tenant=processing_tenant,
        kb_id=kb.id,
        enqueue=False,
        enqueue_page=True,
        cancel_job=None,
        confirm_tenant="wrong-tenant",
        document_id=None,
        job_id=None,
        after=None,
        limit=2,
    )
    with pytest.raises(ValueError, match="exact tenant confirmation"):
        await run(args)
    args.confirm_tenant = processing_tenant
    create_job = backfill.create_job_in_session
    creates = 0

    async def fail_second_job(*positional, **keywords):
        nonlocal creates
        creates += 1
        if creates == 2:
            raise RuntimeError("Admission interrupted")
        return await create_job(*positional, **keywords)

    with monkeypatch.context() as patch:
        patch.setattr(backfill, "create_job_in_session", fail_second_job)
        with pytest.raises(RuntimeError, match="Admission interrupted"):
            await run(args)
    async with get_async_session() as session:
        assert (
            await session.scalar(
                sa.text("SELECT COUNT(*) FROM batch_jobs WHERE metadata->'config'->>'kb_id'=:kb"), {"kb": kb.id}
            )
            == 0
        )
    first, concurrent = await asyncio.gather(run(args), run(args))
    assert first == concurrent
    assert [row["document_id"] for row in first["documents"]] == ["a-retained", "b-retained"]
    assert all(row["status"] == "admitted" for row in first["documents"])
    assert first["next_cursor"] == "b-retained"
    assert await backfill.enqueue_legacy_extraction(kb.id, "a-retained") == first["documents"][0]["job_id"]
    args.after = first["next_cursor"]
    second = await run(args)
    assert [row["status"] for row in second["documents"]] == ["admitted", "unverified_identity"]
    assert "job_id" not in second["documents"][1]
    async with get_async_session() as session:
        jobs = (
            await session.execute(
                sa.text("""
            SELECT j.id,j.status,COUNT(i.item_index) FROM batch_jobs j
            JOIN batch_job_items i ON i.job_id=j.id
            WHERE j.metadata->>'operation'=:operation AND j.metadata->'config'->>'kb_id'=:kb
            GROUP BY j.id,j.status
        """),
                {"operation": backfill.OPERATION, "kb": kb.id},
            )
        ).all()
    assert len(jobs) == 3
    assert all(status == "queued" and count == 1 for _id, status, count in jobs)
    response = json.dumps([first, second])
    assert "knowledge_bases/" not in response and "First retained line" not in response
