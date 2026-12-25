"""Managed originals survive extraction failures, retries, and worker checkpoint recovery."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.batch.job_cancellation import mark_cancelled
from agentflow_core.batch.job_store import (
    BatchJobAlreadyExists,
    create_job_in_session,
    get_results,
    get_status,
    mark_processing,
)
from agentflow_core.batch.processor import process_kb_ingest_job
from agentflow_core.batch.source_jobs import SourceJobSubmission, submit_failed_source_retry_job
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost
from agentflow_core.domain_errors import SourceGenerationConflict
from agentflow_core.job_admission import JobMetadata
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint
from agentflow_core.knowledge.source_files import (
    SourceFileInput,
    SourceIngestItem,
    SourceProcessingFailure,
    advance_source_generations_in_session,
    begin_source_processing,
    fail_source_processing,
    read_source_file_page,
    register_source_files_in_session,
)
from tests.fixtures.knowledge_base_rows import write_kb_row
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


def _source(kb_id: str, document_id: str, content: bytes = b"Supplier incident evidence") -> SourceFileInput:
    return SourceFileInput(
        document_id=document_id,
        object_key=f"knowledge_bases/{kb_id}/{document_id}.txt",
        source_file=f"original/{document_id}.txt",
        original_filename=f"_Supplier résumé [{document_id}].txt",
        media_type="text/plain",
        size_bytes=len(content),
        checksum_sha256=hashlib.sha256(content).hexdigest(),
    )


async def _register(kb_id, sources):
    async with get_async_session() as session:
        versions = await register_source_files_in_session(session, kb_id=UUID(kb_id), sources=sources, state="queued")
        await session.commit()
    return versions


async def _publish(database, source, version):
    await database.add_document_chunks(
        document_id=source.document_id,
        source_file=source.source_file,
        s3_key=source.object_key,
        file_hash=source.checksum_sha256,
        source_version=version,
        chunks=[Document(id=f"{source.document_id}-chunk", content="Published supplier evidence", metadata={})],
        embeddings=[[0.1] * 1536],
    )


async def _failed_sources(kb, sources):
    versions = await _register(kb.id, sources)
    await fail_source_processing(
        kb_id=UUID(kb.id),
        failures=[
            SourceProcessingFailure(**version.model_dump(), error_message="Reader failed") for version in versions
        ],
    )
    return versions


async def _retry(kb_id, versions, tenant_id, *, denied_ids=(), denied_names=()):
    return await submit_failed_source_retry_job(
        kb_id=UUID(kb_id),
        versions=versions,
        user_id=canonical_test_user_id("source-ingestion-owner"),
        tenant_id=tenant_id,
        budget_context=tenant_budget_context(tenant_id),
        denied_document_ids=denied_ids,
        denied_file_names=denied_names,
    )


async def _delete_retry_jobs(job_ids):
    async with get_async_session() as session:
        await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=ANY(:ids)"), {"ids": job_ids})
        await session.commit()


@pytest.mark.parametrize("source_count", [1, 128])
async def test_retry_admits_exact_retained_generations_and_job_in_bounded_io(
    source_kb, processing_tenant, source_count
):
    """Retry must retain identities/bytes and queue every changed generation in one bounded transaction."""
    kb, _database = source_kb
    sources = [_source(kb.id, f"source-{index:04}") for index in range(source_count)]
    versions = await _failed_sources(kb, sources)
    before = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    db = await get_database()
    statements = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        submission = await _retry(kb.id, list(reversed(versions)), processing_tenant)
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        assert len(statements) == 6  # Includes the per-KB pending-work guard, for either cardinality.
        rows = (await read_source_file_page(kb_id=UUID(kb.id))).sources
        assert [row.document_id for row in rows] == [row.document_id for row in before]
        assert all(
            row.model_dump(include=set(SourceFileInput.model_fields))
            == original.model_dump(include=set(SourceFileInput.model_fields))
            and row.generation != original.generation
            and row.state == "queued"
            and row.error_message is None
            for row, original in zip(rows, before, strict=True)
        )
        assert [version.document_id for version in submission.versions] == [
            version.document_id for version in reversed(versions)
        ]
        async with get_async_session() as session:
            items = (
                (
                    await session.execute(
                        sa.text("SELECT item_data FROM batch_job_items WHERE job_id=:id ORDER BY item_index"),
                        {"id": submission.job_id},
                    )
                )
                .scalars()
                .all()
            )
        assert items == [
            SourceIngestItem(source_version=version).model_dump(mode="json") for version in submission.versions
        ]
        job = await get_status(submission.job_id)
        assert (job["status"], job["total_items"], job["processed_items"]) == ("queued", source_count, 0)
        assert job["metadata"]["budget_context"] == tenant_budget_context(processing_tenant).model_dump(
            mode="json", by_alias=True
        )
    finally:
        await _delete_retry_jobs([submission.job_id])


async def test_retry_job_collision_rolls_back_source_generations(source_kb, processing_tenant, monkeypatch):
    """If queue admission fails, files must remain failed at their original generation and diagnostic."""
    kb, _database = source_kb
    versions = await _failed_sources(kb, [_source(kb.id, "one"), _source(kb.id, "two")])
    before = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    job_id = str(uuid4())
    async with get_async_session() as session:
        await create_job_in_session(
            session,
            job_id=job_id,
            user_id=canonical_test_user_id("source-ingestion-owner"),
            items=[SourceIngestItem(source_version=versions[0]).model_dump(mode="json")],
            metadata=JobMetadata(
                operation="kb_ingest",
                runtime_scope_snapshot=None,
                config={"kb_id": kb.id},
                budget_context=tenant_budget_context(processing_tenant).model_dump(mode="json", by_alias=True),
            ),
        )
        await session.commit()
    monkeypatch.setattr("agentflow_core.batch.source_jobs.uuid4", lambda: UUID(job_id))
    try:
        with pytest.raises(BatchJobAlreadyExists, match="identity is already in use"):
            await _retry(kb.id, versions, processing_tenant)
        assert (await read_source_file_page(kb_id=UUID(kb.id))).sources == before
        assert (await get_status(job_id))["total_items"] == 1
    finally:
        await _delete_retry_jobs([job_id])


@pytest.mark.parametrize("conflict", ["stale", "removed", "not_failed", "denied_id", "denied_name", "denied_path"])
async def test_retry_rejects_entire_selection_without_changing_other_files(source_kb, processing_tenant, conflict):
    """A stale, unavailable, denied, or already-running source cannot trigger partial work on allowed peers."""
    kb, database = source_kb
    sources = [_source(kb.id, "one"), _source(kb.id, "two")]
    versions = await _failed_sources(kb, sources)
    denied_ids = ()
    denied_names = ()
    if conflict == "stale":
        versions[1] = versions[1].model_copy(update={"generation": uuid4()})
    elif conflict == "removed":
        await database.retire_source(version=versions[1])
    elif conflict == "not_failed":
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE kb_source_files SET state='processing' WHERE kb_id=:id AND document_id='two'"),
                {"id": UUID(kb.id)},
            )
            await session.commit()
    elif conflict == "denied_id":
        denied_ids = (sources[1].document_id,)
    elif conflict == "denied_name":
        denied_names = (sources[1].original_filename,)
    else:
        denied_names = (sources[1].source_file,)
    before = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    with pytest.raises(SourceGenerationConflict, match="Sources changed, are unavailable, or cannot be retried"):
        await _retry(kb.id, versions, processing_tenant, denied_ids=denied_ids, denied_names=denied_names)
    assert (await read_source_file_page(kb_id=UUID(kb.id))).sources == before
    async with get_async_session() as session:
        assert (
            await session.scalar(
                sa.text("SELECT COUNT(*) FROM batch_jobs WHERE metadata->'config'->>'kb_id'=:id"), {"id": kb.id}
            )
            == 0
        )


async def test_duplicate_retry_clicks_admit_only_one_job(source_kb, processing_tenant):
    """Concurrent submissions carrying the same failed generation must queue only one retry."""
    kb, _database = source_kb
    versions = await _failed_sources(kb, [_source(kb.id, "one")])
    results = await asyncio.gather(
        _retry(kb.id, versions, processing_tenant),
        _retry(kb.id, versions, processing_tenant),
        return_exceptions=True,
    )
    submissions = [result for result in results if isinstance(result, SourceJobSubmission)]
    try:
        assert len(submissions) == 1
        assert len([result for result in results if isinstance(result, SourceGenerationConflict)]) == 1
        rows = (await read_source_file_page(kb_id=UUID(kb.id))).sources
        assert (rows[0].generation, rows[0].state) == (submissions[0].versions[0].generation, "queued")
        async with get_async_session() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT COUNT(*) FROM batch_jobs WHERE metadata->'config'->>'kb_id'=:id"), {"id": kb.id}
                )
                == 1
            )
    finally:
        await _delete_retry_jobs([submission.job_id for submission in submissions])


@pytest.mark.parametrize("empty_unavailable", [False, True], ids=["published", "empty-unavailable"])
async def test_retry_worker_reads_stored_original_after_reload(
    source_kb, processing_tenant, monkeypatch, tmp_path, empty_unavailable
):
    """Reloaded retry preserves old evidence or recovers an empty paused KB without enabling its availability."""
    kb, database = source_kb
    content = b"Supplier incident response needs evidence for recovery and improvement."
    source = _source(kb.id, "retained", content)
    versions = await _register(kb.id, [source])
    await _publish(database, source, versions[0])
    if empty_unavailable:
        async with get_async_session() as session:
            versions = await advance_source_generations_in_session(session, kb_id=UUID(kb.id), versions=versions)
            await session.commit()
        await database.publish_empty_source(
            version=versions[0],
            s3_key=source.object_key,
            source_file=source.source_file,
            file_hash=source.checksum_sha256,
        )
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE knowledge_bases SET available=FALSE WHERE id=:id"), {"id": UUID(kb.id)}
            )
            await session.commit()
    async with get_async_session() as session:
        failed_versions = await advance_source_generations_in_session(session, kb_id=UUID(kb.id), versions=versions)
        await session.commit()
    await fail_source_processing(
        kb_id=UUID(kb.id),
        failures=[SourceProcessingFailure(**failed_versions[0].model_dump(), error_message="Provider unavailable")],
    )
    downloads = []
    embedding_inputs = []

    async def download(object_key):
        assert object_key == source.object_key
        path = tmp_path / "retained-original.txt"
        path.write_bytes(content)
        downloads.append(path)
        return str(path)

    async def embed(_self, documents, batch_size=256):
        embedding_inputs.extend(documents)
        return [[0.1] * 1536 for _ in documents]

    monkeypatch.setattr(
        "agentflow_core.knowledge.knowledge_base.get_s3_service",
        lambda _tenant: SimpleNamespace(download_kb_file=download),
    )
    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    submission = await _retry(kb.id, failed_versions, processing_tenant)
    try:
        before = (await read_source_file_page(kb_id=UUID(kb.id))).sources[0]
        assert (before.state, before.chunk_count, before.published_generation) == (
            "queued",
            0 if empty_unavailable else 1,
            None if empty_unavailable else versions[0].generation,
        )
        from agentflow_core.knowledge import kb_registry

        kb_registry.clear()
        await process_kb_ingest_job(submission.job_id, {"kb_id": kb.id}, processing_tenant)
        assert (await get_status(submission.job_id))["status"] == "completed"
        assert [row["result"]["status"] for row in await get_results(submission.job_id, limit=10)] == [
            "added" if empty_unavailable else "updated"
        ]
        after = (await read_source_file_page(kb_id=UUID(kb.id))).sources[0]
        assert (after.state, after.chunk_count, after.published_generation) == (
            "indexed",
            1,
            submission.versions[0].generation,
        )
        assert after.object_key == source.object_key and after.original_filename == source.original_filename
        assert len(downloads) == 1 and all(not path.exists() for path in downloads)
        assert embedding_inputs == [content.decode()]
        async with get_async_session() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT content FROM kb_documents WHERE kb_id=:id AND document_id=:document_id"),
                    {"id": UUID(kb.id), "document_id": source.document_id},
                )
                == content.decode()
            )
            assert (
                await session.execute(
                    sa.text(
                        "SELECT (published_at IS NOT NULL AND archived_at IS NULL) AS is_active, "
                        "source_index_empty, available FROM knowledge_bases WHERE id=:id"
                    ),
                    {"id": UUID(kb.id)},
                )
            ).one() == (True, False, not empty_unavailable)
    finally:
        await _delete_retry_jobs([submission.job_id])


@pytest.mark.parametrize("source_count", [1, 128])
async def test_claim_page_checks_effective_settings_in_bounded_io_and_preserves_input_order(source_kb, source_count):
    """A page claim must not become one transaction or lookup per file."""
    kb, _database = source_kb
    sources = [_source(kb.id, f"source-{index:04}") for index in range(source_count)]
    versions = await _register(kb.id, sources)
    db = await get_database()
    statements = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        claimed = await begin_source_processing(
            kb_id=UUID(kb.id), versions=list(reversed(versions)), processing_fingerprint=build_kb_cache_fingerprint(kb)
        )
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert len(statements) == 3
    assert [(row.document_id, row.state, row.generation) for row in claimed] == [
        (version.document_id, "processing", version.generation) for version in reversed(versions)
    ]


@pytest.mark.parametrize("conflict", ["worker_settings", "admitted_settings", "generation", "removed"])
async def test_invalid_claim_does_not_partially_start_the_other_file(source_kb, conflict):
    """One invalid generation/settings snapshot must roll back the whole page before provider work."""
    kb, database = source_kb
    sources = [_source(kb.id, "one"), _source(kb.id, "two")]
    versions = await _register(kb.id, sources)
    fingerprint = build_kb_cache_fingerprint(kb)
    if conflict == "worker_settings":
        fingerprint = "b" * 64
    elif conflict == "removed":
        await database.retire_source(version=versions[0])
    else:
        async with get_async_session() as session:
            if conflict == "generation":
                await advance_source_generations_in_session(session, kb_id=UUID(kb.id), versions=[versions[0]])
            else:
                await session.execute(
                    sa.text(
                        "UPDATE knowledge_bases SET config=jsonb_set(config, '{cache_fingerprint}', "
                        "to_jsonb(CAST(:fp AS text))) WHERE id=:id"
                    ),
                    {"fp": "b" * 64, "id": UUID(kb.id)},
                )
                fingerprint = "b" * 64
            await session.commit()
    with pytest.raises(SourceGenerationConflict):
        await begin_source_processing(kb_id=UUID(kb.id), versions=versions, processing_fingerprint=fingerprint)
    assert [(row.document_id, row.state) for row in (await read_source_file_page(kb_id=UUID(kb.id))).sources] == (
        [("two", "queued")] if conflict == "removed" else [("one", "queued"), ("two", "queued")]
    )


async def test_failed_attempt_cannot_clobber_publication_removal_or_new_retry(source_kb):
    """Late failure reporting must never make a completed/newer/removed source look failed."""
    kb, database = source_kb
    sources = [_source(kb.id, key) for key in ("published", "retry", "removed")]
    versions = await _register(kb.id, sources)
    for source, version in zip(sources, versions, strict=True):
        await _publish(database, source, version)
    async with get_async_session() as session:
        retried = await advance_source_generations_in_session(session, kb_id=UUID(kb.id), versions=[versions[1]])
        await session.commit()
    await database.retire_source(version=versions[2])
    await fail_source_processing(
        kb_id=UUID(kb.id),
        failures=[
            SourceProcessingFailure(**version.model_dump(), error_message="Late extraction error")
            for version in versions
        ],
    )
    rows = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    assert [(row.document_id, row.state, row.error_message, row.chunk_count) for row in rows] == [
        ("published", "indexed", None, 1),
        ("retry", "queued", None, 1),
    ]
    await begin_source_processing(
        kb_id=UUID(kb.id), versions=retried, processing_fingerprint=build_kb_cache_fingerprint(kb)
    )
    await fail_source_processing(
        kb_id=UUID(kb.id),
        failures=[SourceProcessingFailure(**retried[0].model_dump(), error_message="Extraction failed")],
    )
    rows = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    assert [(row.document_id, row.state, row.chunk_count) for row in rows] == [
        ("published", "indexed", 1),
        ("retry", "failed", 1),
    ]
    assert rows[1].published_generation == versions[1].generation


@pytest.mark.parametrize("corruption", ["missing", "wrong_key", "wrong_hash", "empty_with_chunks"])
async def test_checkpoint_recovery_rejects_corrupt_published_projection(source_kb, corruption):
    """A terminal source row cannot authorize success when its published evidence is missing or wrong."""
    kb, database = source_kb
    source = _source(kb.id, "published")
    version = (await _register(kb.id, [source]))[0]
    await _publish(database, source, version)
    statements = {
        "missing": "DELETE FROM kb_documents WHERE kb_id=:id",
        "wrong_key": "UPDATE kb_documents SET s3_key='knowledge_bases/wrong/original.txt' WHERE kb_id=:id",
        "wrong_hash": "UPDATE kb_documents SET file_hash='wrong' WHERE kb_id=:id",
        "empty_with_chunks": "UPDATE kb_source_files SET state='empty', published_generation=NULL WHERE kb_id=:id",
    }
    async with get_async_session() as session:
        await session.execute(sa.text(statements[corruption]), {"id": UUID(kb.id)})
        await session.commit()
    with pytest.raises(SourceGenerationConflict, match="projection is incomplete"):
        await begin_source_processing(
            kb_id=UUID(kb.id), versions=[version], processing_fingerprint=build_kb_cache_fingerprint(kb)
        )


async def test_worker_indexes_exact_originals_and_recovers_checkpoint_without_repeating_provider_work(
    source_kb, processing_tenant, monkeypatch, tmp_path
):
    """Actual extraction/publication and durable job results agree for good, empty, and malformed inputs."""
    kb, database = source_kb
    contents = {
        "good": b"NIST supplier incident response evidence must cover recovery and improvement.",
        "empty": b"  \n",
        "broken": b"not a PDF",
    }
    sources = [_source(kb.id, key, content) for key, content in contents.items()]
    sources[2] = sources[2].model_copy(
        update={
            "object_key": f"knowledge_bases/{kb.id}/broken.pdf",
            "source_file": "original/broken.pdf",
            "original_filename": "_Supplier résumé [broken].pdf",
            "media_type": "application/pdf",
        }
    )
    downloads = []
    embedding_inputs = []

    async def download(s3_key):
        source = next(source for source in sources if source.object_key == s3_key)
        path = tmp_path / f"download-{len(downloads)}{Path(s3_key).suffix}"
        path.write_bytes(contents[source.document_id])
        downloads.append(path)
        return str(path)

    async def embed(_self, documents, batch_size=256):
        embedding_inputs.extend(documents)
        return [[0.1] * 1536 for _ in documents]

    monkeypatch.setattr(
        "agentflow_core.knowledge.knowledge_base.get_s3_service",
        lambda _tenant: SimpleNamespace(download_kb_file=download),
    )
    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    metadata = JobMetadata(
        operation="kb_ingest",
        runtime_scope_snapshot=None,
        config={"kb_id": kb.id},
        budget_context=tenant_budget_context(processing_tenant).model_dump(mode="json", by_alias=True),
    )
    jobs = []
    try:
        job_id = f"source-ingest-{uuid4()}"
        jobs.append(job_id)
        async with get_async_session() as session:
            versions = await register_source_files_in_session(
                session, kb_id=UUID(kb.id), sources=sources, state="queued"
            )
            await create_job_in_session(
                session,
                job_id=job_id,
                user_id=canonical_test_user_id("source-ingestion-owner"),
                items=[SourceIngestItem(source_version=version).model_dump(mode="json") for version in versions],
                metadata=metadata,
            )
            await session.commit()
        await process_kb_ingest_job(job_id, {"kb_id": kb.id}, processing_tenant)
        assert (await get_status(job_id))["status"] == "completed"
        results = await get_results(job_id, limit=10)
        assert [
            (row["index"], row["status"], row["result"]["status"] if row["result"] else None) for row in results
        ] == [(0, "completed", "added"), (1, "completed", "skipped_empty"), (2, "failed", None)]
        rows = {row.document_id: row for row in (await read_source_file_page(kb_id=UUID(kb.id))).sources}
        assert {key: row.state for key, row in rows.items()} == {
            "broken": "failed",
            "empty": "empty",
            "good": "indexed",
        }
        assert all(
            rows[source.document_id].original_filename == source.original_filename
            and rows[source.document_id].checksum_sha256 == source.checksum_sha256
            for source in sources
        )
        assert rows["good"].chunk_count == 1 and rows["empty"].chunk_count == rows["broken"].chunk_count == 0
        async with get_async_session() as session:
            chunk = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT document_id, source_file, s3_key, chunk_metadata FROM kb_documents WHERE kb_id=:id"
                        ),
                        {"id": UUID(kb.id)},
                    )
                )
                .mappings()
                .one()
            )
        assert (
            chunk["document_id"],
            chunk["source_file"],
            chunk["s3_key"],
            chunk["chunk_metadata"]["original_filename"],
        ) == (sources[0].document_id, sources[0].source_file, sources[0].object_key, sources[0].original_filename)
        assert len(downloads) == 3 and all(not path.exists() for path in downloads)
        assert len(embedding_inputs) == 1
        replay_id = f"source-ingest-{uuid4()}"
        jobs.append(replay_id)
        async with get_async_session() as session:
            await create_job_in_session(
                session,
                job_id=replay_id,
                user_id=canonical_test_user_id("source-ingestion-owner"),
                items=[SourceIngestItem(source_version=version).model_dump(mode="json") for version in versions[:2]],
                metadata=metadata,
            )
            await session.commit()
        await process_kb_ingest_job(replay_id, {"kb_id": kb.id}, processing_tenant)
        assert (await get_status(replay_id))["status"] == "completed"
        assert [row["result"]["status"] for row in await get_results(replay_id, limit=10)] == [
            "skipped",
            "skipped_empty",
        ]
        assert len(downloads) == 3 and len(embedding_inputs) == 1
        assert await database.source_inventory_is_complete() is True
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=ANY(:ids)"), {"ids": jobs})
            await session.commit()


@pytest.mark.parametrize(
    "conflict", ["stale_generation", "changed_settings", "changed_original", "cancel_during_embedding", "cancel_empty"]
)
async def test_worker_rejects_invalid_attempt_before_embedding_and_preserves_published_evidence(
    source_kb, processing_tenant, monkeypatch, tmp_path, conflict
):
    """The real worker must enforce custody before it can spend on or replace an invalid attempt."""
    kb, database = source_kb
    original_bytes = b" " if conflict == "cancel_empty" else b"Supplier incident evidence"
    source = _source(kb.id, "original", original_bytes)
    original = (await _register(kb.id, [source]))[0]
    await _publish(database, source, original)
    job_id = f"source-ingest-{uuid4()}"
    downloads = []
    embedding_inputs = []

    async def download(s3_key):
        assert s3_key == source.object_key
        path = tmp_path / "changed.txt"
        path.write_bytes(b"X" * len(original_bytes) if conflict == "changed_original" else original_bytes)
        downloads.append(path)
        if conflict == "cancel_empty":
            assert await mark_cancelled(job_id)
        return str(path)

    async def embed(_self, documents, batch_size=256):
        embedding_inputs.extend(documents)
        if conflict == "cancel_during_embedding":
            assert await mark_cancelled(job_id)
        return [[0.1] * 1536 for _ in documents]

    monkeypatch.setattr(
        "agentflow_core.knowledge.knowledge_base.get_s3_service",
        lambda _tenant: SimpleNamespace(download_kb_file=download),
    )
    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    try:
        async with get_async_session() as session:
            attempted = (await advance_source_generations_in_session(session, kb_id=UUID(kb.id), versions=[original]))[
                0
            ]
            await create_job_in_session(
                session,
                job_id=job_id,
                user_id=canonical_test_user_id("source-ingestion-owner"),
                items=[SourceIngestItem(source_version=attempted).model_dump(mode="json")],
                metadata=JobMetadata(
                    operation="kb_ingest",
                    runtime_scope_snapshot=None,
                    config={"kb_id": kb.id},
                    budget_context=tenant_budget_context(processing_tenant).model_dump(mode="json", by_alias=True),
                ),
            )
            await session.commit()
        if conflict == "stale_generation":
            async with get_async_session() as session:
                await advance_source_generations_in_session(session, kb_id=UUID(kb.id), versions=[attempted])
                await session.commit()
        elif conflict == "changed_settings":
            kb.chunk_size = 1024
            await write_kb_row(kb)
        if conflict in {"changed_original", "cancel_during_embedding", "cancel_empty"}:
            await process_kb_ingest_job(job_id, {"kb_id": kb.id}, processing_tenant)
        else:
            with pytest.raises(SourceGenerationConflict):
                await process_kb_ingest_job(job_id, {"kb_id": kb.id}, processing_tenant)
        cancelled = conflict.startswith("cancel_")
        assert (await get_status(job_id))["status"] == ("cancelled" if cancelled else "failed")
        assert len(embedding_inputs) == (1 if conflict == "cancel_during_embedding" else 0)
        assert len(downloads) == (1 if conflict == "changed_original" or cancelled else 0)
        assert all(not path.exists() for path in downloads)
        row = (await read_source_file_page(kb_id=UUID(kb.id))).sources[0]
        assert (row.state, row.chunk_count, row.published_generation) == (
            "queued" if conflict == "stale_generation" else "failed",
            1,
            original.generation,
        )
        async with get_async_session() as session:
            content = await session.scalar(
                sa.text("SELECT content FROM kb_documents WHERE kb_id=:id"), {"id": UUID(kb.id)}
            )
        assert content == "Published supplier evidence"
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=:id"), {"id": job_id})
            await session.commit()


@pytest.mark.parametrize("phase", ["claim", "failure"])
async def test_cancelled_claim_cannot_start_sources_or_record_late_failures(source_kb, processing_tenant, phase):
    """Job cancellation and source status changes share the same row lock and claim fence."""
    kb, _database = source_kb
    source = _source(kb.id, "one")
    job_id = f"source-ingest-{uuid4()}"
    try:
        async with get_async_session() as session:
            versions = await register_source_files_in_session(
                session, kb_id=UUID(kb.id), sources=[source], state="queued"
            )
            await create_job_in_session(
                session,
                job_id=job_id,
                user_id=canonical_test_user_id("source-ingestion-owner"),
                items=[SourceIngestItem(source_version=version).model_dump(mode="json") for version in versions],
                metadata=JobMetadata(
                    operation="kb_ingest",
                    runtime_scope_snapshot=None,
                    config={"kb_id": kb.id},
                ),
            )
            await session.commit()
        ownership = await mark_processing(job_id)
        assert ownership is not None
        if phase == "failure":
            await begin_source_processing(
                kb_id=UUID(kb.id),
                versions=versions,
                processing_fingerprint=build_kb_cache_fingerprint(kb),
                job_ownership=ownership,
            )
        assert await mark_cancelled(job_id)
        with pytest.raises(BatchJobClaimLost):
            if phase == "claim":
                await begin_source_processing(
                    kb_id=UUID(kb.id),
                    versions=versions,
                    processing_fingerprint=build_kb_cache_fingerprint(kb),
                    job_ownership=ownership,
                )
            else:
                await fail_source_processing(
                    kb_id=UUID(kb.id),
                    failures=[SourceProcessingFailure(**versions[0].model_dump(), error_message="Late worker failure")],
                    job_ownership=ownership,
                )
        row = (await read_source_file_page(kb_id=UUID(kb.id))).sources[0]
        assert (row.state, row.error_message) == ("failed", "Operation cancelled by user request")
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=:id"), {"id": job_id})
            await session.commit()


@pytest.mark.parametrize("document_count", [1, 25])
async def test_orphan_chunk_deletion_uses_one_guarded_transaction_at_both_cardinalities(
    source_kb, monkeypatch, document_count
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import agentflow_core.knowledge.vectordb.pgvector_db as vector_module
    from agentflow_core.knowledge.vectordb.pgvector_db import DocumentChunkBatch

    kb, database = source_kb
    selected = [f"orphan-{index}" for index in range(document_count)]
    await database.add_document_chunk_batches(
        [
            DocumentChunkBatch(
                document_id=identity,
                chunks=[Document(content=identity, metadata={})],
                embeddings=[[0.1] * 1536],
                file_hash=identity,
                source_file=f"{identity}.txt",
                s3_key=f"knowledge_bases/{kb.id}/{identity}.txt",
            )
            for identity in [*selected, "keep"]
        ]
    )
    original_connection = vector_module.tenant_asyncpg_connection
    calls = []

    @asynccontextmanager
    async def checked_connection():
        async with original_connection() as connection:

            async def fetchrow(sql, *args):
                calls.append("fetchrow")
                return await connection.fetchrow(sql, *args)

            async def fetchval(sql, *args):
                calls.append("fetchval")
                return await connection.fetchval(sql, *args)

            async def fetch(sql, *args):
                calls.append("fetch")
                return await connection.fetch(sql, *args)

            async def execute(sql, *args):
                calls.append("execute")
                return await connection.execute(sql, *args)

            yield SimpleNamespace(
                transaction=connection.transaction, fetchrow=fetchrow, fetchval=fetchval, fetch=fetch, execute=execute
            )

    with monkeypatch.context() as patch:
        patch.setattr(vector_module, "tenant_asyncpg_connection", checked_connection)
        assert await database.delete_document_chunks_many([*selected, selected[0], "already-absent"]) == document_count
    # Chunk retirement and a bounded exact-key receipt/job now commit together.
    # The round-trip budget stays constant as the selected document count grows.
    assert len(calls) == 9
    assert [document["document_id"] for document in await database.list_documents()] == ["keep"]


async def test_orphan_chunk_batch_preserves_all_rows_when_any_source_generation_requires_ownership(source_kb):
    from agentflow_core.knowledge.vectordb.pgvector_db import DocumentChunkBatch

    kb, database = source_kb
    identities = ["untracked", "managed"]
    await database.add_document_chunk_batches(
        [
            DocumentChunkBatch(
                document_id=identity,
                chunks=[Document(content=identity, metadata={})],
                embeddings=[[0.1] * 1536],
                file_hash=identity,
                source_file=f"{identity}.txt",
                s3_key=f"knowledge_bases/{kb.id}/{identity}.txt",
            )
            for identity in identities
        ]
    )
    await _register(kb.id, [_source(kb.id, "managed")])
    with pytest.raises(SourceGenerationConflict):
        await database.delete_document_chunks_many(identities)
    assert {document["document_id"] for document in await database.list_documents()} == set(identities)
