"""Source custody must survive empty extraction, retries, worker races, and failed index writes.

These tests own a migrated disposable tenant. They use real PostgreSQL locks
and chunks; deterministic vectors isolate storage semantics from provider quality.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
import importlib
import json
from uuid import UUID, uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import asyncpg
import pytest
import sqlalchemy as sa

from framework.database.connection import get_async_session, get_database
from framework.database.migration_models import Agent, KBSourceFileModel
from framework.knowledge import kb_registry
from framework.knowledge.base import Document
from framework.knowledge.kb_lookup import (
    list_knowledge_bases,
    load_knowledge_base_by_name,
    load_knowledge_base_for_runtime,
    load_knowledge_base_without_initialization,
)
from framework.knowledge.kb_persistence import (
    WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
    build_kb_cache_fingerprint,
    publish_provisional_website_ingestion,
)
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.processing_status import write_processing_status
from framework.knowledge.source_files import (
    SourceFileInput,
    SourceGenerationConflict,
    SourceVersion,
    admit_initial_source_files,
    advance_source_generations_in_session,
    list_source_files,
    register_source_files_in_session,
)
from framework.knowledge.system_kbs import SystemKBSpec, sync_system_kb_catalog
from framework.knowledge.vectordb.pgvector_db import DocumentChunkBatch, PGVectorDB

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


async def test_stale_metadata_save_preserves_current_processing_status(source_kb):
    kb, _database = source_kb
    await kb.save_to_database(processing_status="ready")
    stale = await KnowledgeBase.load_from_database(kb.id)
    assert stale.to_dict()["processing_status"] == "ready"
    async with get_async_session() as session:
        await write_processing_status(session, kb.id, "failed")
        await session.commit()
    stale.description = "Edited after processing failed"
    await stale.save_to_database()
    reloaded = await KnowledgeBase.load_from_database(kb.id)
    assert reloaded.description == "Edited after processing failed"
    assert reloaded.to_dict()["processing_status"] == "failed"
    assert "processing_status" not in reloaded.source_config.get("website", {})


def _source(kb_id: str, document_id: str, *, filename="Quarterly résumé [final].pdf") -> SourceFileInput:
    return SourceFileInput(
        document_id=document_id,
        object_key=f"knowledge_bases/{kb_id}/{document_id}.pdf",
        source_file=f"original/{document_id}.pdf",
        original_filename=filename,
        media_type="application/pdf",
        size_bytes=123,
        checksum_sha256="a" * 64,
    )


async def _register(kb_id: str, sources: list[SourceFileInput]) -> list[SourceVersion]:
    async with get_async_session() as session:
        versions = await register_source_files_in_session(session, kb_id=UUID(kb_id), sources=sources, state="queued")
        await session.commit()
    return versions


async def _retry(kb_id: str, versions: list[SourceVersion]) -> list[SourceVersion]:
    async with get_async_session() as session:
        admitted = await advance_source_generations_in_session(session, kb_id=UUID(kb_id), versions=versions)
        await session.commit()
    return admitted


async def _wait_for_kb_lock(database: PGVectorDB) -> None:
    async with database._pool.acquire() as conn:
        while not await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
            "AND wait_event_type = 'Lock' AND query LIKE '%knowledge_bases%FOR UPDATE%')"
        ):
            await asyncio.sleep(0.01)


def _batch(source: SourceFileInput, version: SourceVersion | None, *, content="Original searchable evidence"):
    return DocumentChunkBatch(
        document_id=source.document_id,
        chunks=[Document(id=f"{source.document_id}-chunk", content=content, metadata={})],
        embeddings=[[0.1] * 1536],
        file_hash="a" * 64,
        source_file=source.source_file,
        s3_key=source.object_key,
        source_version=version,
    )


async def _write(
    database: PGVectorDB,
    source: SourceFileInput,
    version: SourceVersion | None,
    *,
    content="Original searchable evidence",
):
    batch = _batch(source, version, content=content)
    await database.add_document_chunks(
        document_id=batch.document_id,
        chunks=batch.chunks,
        embeddings=batch.embeddings,
        file_hash=batch.file_hash,
        s3_key=batch.s3_key,
        source_file=batch.source_file,
        source_version=batch.source_version,
    )


@pytest.mark.parametrize("source_count", [1, 128])
async def test_inventory_lists_originals_without_chunks_in_one_read(source_kb, source_count):
    """Failed/empty originals cannot disappear or require a storage lookup per file."""
    kb, database = source_kb
    sources = [_source(kb.id, f"doc-{index:04}") for index in range(source_count)]
    versions = await _register(kb.id, sources)
    await _write(database, sources[0], versions[0])
    empty = _source(kb.id, "empty", filename="_empty résumé.pdf")
    failed = _source(kb.id, "failed", filename="Tables & diagrams.pptx")
    unknown = _source(kb.id, "unknown", filename=None)
    empty_version, _, _ = await _register(kb.id, [empty, failed, unknown])
    await database.publish_empty_source(
        version=empty_version, s3_key=empty.object_key, source_file=empty.source_file, file_hash="a" * 64
    )
    async with get_async_session() as session:
        await session.execute(
            sa.update(KBSourceFileModel)
            .where(KBSourceFileModel.kb_id == UUID(kb.id), KBSourceFileModel.document_id == "failed")
            .values(state="failed", error_message="Unsupported embedded image"),
        )
        await session.commit()

    db = await get_database()
    statements = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        rows = await list_source_files(kb_id=UUID(kb.id), limit=1000)
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert len(statements) == 1
    assert [row.document_id for row in rows] == [source.document_id for source in sources] + [
        "empty",
        "failed",
        "unknown",
    ]
    records = {row.document_id: row for row in rows}
    assert (records[sources[0].document_id].state, records[sources[0].document_id].chunk_count) == ("indexed", 1)
    assert records[sources[0].document_id].published_generation == versions[0].generation
    assert (records["empty"].state, records["empty"].chunk_count, records["empty"].original_filename) == (
        "empty",
        0,
        "_empty résumé.pdf",
    )
    assert (records["failed"].state, records["failed"].chunk_count, records["failed"].error_message) == (
        "failed",
        0,
        "Unsupported embedded image",
    )
    assert records["unknown"].original_filename is None
    assert all(row.size_bytes == 123 and row.checksum_sha256 == "a" * 64 for row in rows)
    pages = []
    cursor = None
    while page := await list_source_files(kb_id=UUID(kb.id), after_document_id=cursor, limit=17):
        pages.extend(row.document_id for row in page)
        cursor = page[-1].document_id
    assert pages == [row.document_id for row in rows]
    assert await list_source_files(kb_id=uuid4()) == []


async def test_registration_and_retry_roll_back_with_their_owner_transaction(source_kb):
    """Failed job admission cannot leave orphan sources or invalidate the published generation."""
    kb, database = source_kb
    original = _source(kb.id, "original")
    version = (await _register(kb.id, [original]))[0]
    await _write(database, original, version)
    async with get_async_session() as session:
        await register_source_files_in_session(
            session, kb_id=UUID(kb.id), sources=[_source(kb.id, "orphan")], state="queued"
        )
        await advance_source_generations_in_session(session, kb_id=UUID(kb.id), versions=[version])
        await session.rollback()
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [
        (row.document_id, row.generation, row.published_generation, row.state, row.chunk_count) for row in rows
    ] == [("original", version.generation, version.generation, "indexed", 1)]


@pytest.mark.parametrize(
    "defect", ["stale", "unfenced", "wrong_object", "wrong_source", "wrong_chunk_source", "wrong_hash", "missing"]
)
async def test_index_publication_rejects_stale_or_unowned_source_identity(source_kb, defect):
    """A stale or malformed worker cannot replace an already published source's chunks."""
    kb, database = source_kb
    source = _source(kb.id, "original")
    version = (await _register(kb.id, [source]))[0]
    await _write(database, source, version)
    admitted = (await _retry(kb.id, [version]))[0]
    batch = _batch(source, admitted, content="Forbidden replacement")
    if defect == "stale":
        batch = replace(batch, source_version=version)
    elif defect == "unfenced":
        batch = replace(batch, source_version=None)
    elif defect == "wrong_object":
        batch = replace(batch, s3_key=f"knowledge_bases/{kb.id}/other.pdf")
    elif defect == "wrong_source":
        batch = replace(batch, source_file="other.pdf")
    elif defect == "wrong_chunk_source":
        batch.chunks[0].metadata["source_file"] = "other.pdf"
    elif defect == "wrong_hash":
        batch = replace(batch, file_hash="b" * 64)
    else:
        batch = _batch(_source(kb.id, "missing"), SourceVersion(document_id="missing", generation=uuid4()))
    with pytest.raises(SourceGenerationConflict, match="Source changed or was removed"):
        if defect == "missing":
            await _write(database, _source(kb.id, "missing"), batch.source_version)
        else:
            await database.replace_all_document_chunks([batch])
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [
        (row.document_id, row.generation, row.published_generation, row.state, row.chunk_count) for row in rows
    ] == [("original", admitted.generation, version.generation, "queued", 1)]
    assert (await database.fetch_document_chunks("original"))[0].content == "Original searchable evidence"


async def test_removed_source_and_recreated_kb_reject_previous_workers(source_kb):
    """Removing and later recreating the same source identity cannot re-admit an old worker (ABA)."""
    kb, database = source_kb
    source = _source(kb.id, "original")
    version = (await _register(kb.id, [source]))[0]
    await _write(database, source, version)
    removed = await database.retire_source(version=version)
    assert (removed.object_key, removed.chunks_deleted) == (source.object_key, 1)
    assert await list_source_files(kb_id=UUID(kb.id)) == []
    assert await database.fetch_document_chunks("original") == []
    with pytest.raises(SourceGenerationConflict, match="Source changed or was removed"):
        await _write(database, source, version)
    with pytest.raises(SourceGenerationConflict, match="Source changed or was removed"):
        await database.publish_empty_source(
            version=version, s3_key=source.object_key, source_file=source.source_file, file_hash="a" * 64
        )
    with pytest.raises(SourceGenerationConflict, match="Sources changed, are unavailable, or cannot be retried"):
        await _retry(kb.id, [version])
    async with get_async_session() as session:
        await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id = :id"), {"id": UUID(kb.id)})
        await session.commit()
    await kb.save_to_database()
    recreated = (await _register(kb.id, [source]))[0]
    assert recreated.generation != version.generation
    with pytest.raises(SourceGenerationConflict, match="Source changed or was removed"):
        await _write(database, source, version)
    await _write(database, source, recreated, content="Recreated source evidence")
    assert (await database.fetch_document_chunks("original"))[0].content == "Recreated source evidence"


async def test_removal_waits_for_index_publication_then_removes_its_chunks(source_kb, monkeypatch):
    """Removal racing with a publishing worker must leave no searchable resurrection."""
    kb, database = source_kb
    source = _source(kb.id, "original")
    version = (await _register(kb.id, [source]))[0]
    inserting = asyncio.Event()
    release = asyncio.Event()
    real_insert = database._insert_prepared_document_chunk_batch

    async def paused_insert(*args):
        inserting.set()
        await release.wait()
        await real_insert(*args)

    monkeypatch.setattr(database, "_insert_prepared_document_chunk_batch", paused_insert)
    writer = asyncio.create_task(_write(database, source, version))
    remover = None
    try:
        await asyncio.wait_for(inserting.wait(), 5)
        remover = asyncio.create_task(database.retire_source(version=version))

        await asyncio.wait_for(_wait_for_kb_lock(database), 5)
        assert not remover.done()
        release.set()
        await asyncio.wait_for(writer, 5)
        removed = await asyncio.wait_for(remover, 5)
        assert (removed.object_key, removed.chunks_deleted) == (source.object_key, 1)
    finally:
        release.set()
        await asyncio.gather(writer, *([remover] if remover is not None else []), return_exceptions=True)
    assert await database.fetch_document_chunks("original") == []
    assert await list_source_files(kb_id=UUID(kb.id)) == []


@pytest.mark.parametrize("writer_document", ["original", "different-new-source"])
async def test_registering_source_fences_an_already_started_untracked_writer(source_kb, writer_document):
    """An uncommitted custody registration must not permit an older untracked writer to publish through the gap."""
    kb, database = source_kb
    source = _source(kb.id, "original")
    writer = None
    try:
        async with get_async_session() as session:
            await register_source_files_in_session(session, kb_id=UUID(kb.id), sources=[source], state="queued")
            writer = asyncio.create_task(_write(database, _source(kb.id, writer_document), None))
            await asyncio.wait_for(_wait_for_kb_lock(database), 5)
            assert not writer.done()
            await session.commit()
        with pytest.raises(SourceGenerationConflict, match="Source changed or was removed"):
            await asyncio.wait_for(writer, 5)
    finally:
        if writer is not None:
            await asyncio.gather(writer, return_exceptions=True)
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [(row.document_id, row.state, row.chunk_count, row.published_generation) for row in rows] == [
        ("original", "queued", 0, None)
    ]
    assert await database.fetch_document_chunks("original") == []
    assert await database.fetch_document_chunks(writer_document) == []


async def test_failed_source_removal_rolls_back_custody_chunks_and_activation(source_kb):
    """A failed chunk removal must retain source custody and searchable evidence in its prior active state."""
    kb, database = source_kb
    source = _source(kb.id, "original")
    version = (await _register(kb.id, [source]))[0]
    await _write(database, source, version)
    fault = f"source_removal_fault_{uuid4().hex}"
    async with database._pool.acquire() as conn:
        await conn.execute(
            f"CREATE FUNCTION {fault}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            f"IF OLD.kb_id = '{kb.id}'::uuid THEN RAISE EXCEPTION 'Source removal fault'; END IF; RETURN OLD; END $$"
        )
        await conn.execute(
            f"CREATE TRIGGER {fault} BEFORE DELETE ON kb_documents FOR EACH ROW EXECUTE FUNCTION {fault}()"
        )
    try:
        with pytest.raises(asyncpg.RaiseError, match="Source removal fault"):
            await database.retire_source(version=version)
    finally:
        async with database._pool.acquire() as conn:
            await conn.execute(f"DROP TRIGGER {fault} ON kb_documents")
            await conn.execute(f"DROP FUNCTION {fault}()")
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [row.document_id for row in rows] == [source.document_id]
    row = rows[0]
    assert (row.document_id, row.state, row.generation, row.published_generation, row.chunk_count) == (
        source.document_id,
        "indexed",
        version.generation,
        version.generation,
        1,
    )
    assert (await database.fetch_document_chunks("original"))[0].content == "Original searchable evidence"
    async with get_async_session() as session:
        assert (
            await session.scalar(sa.text("SELECT is_active FROM knowledge_bases WHERE id = :id"), {"id": UUID(kb.id)})
            is True
        )


async def test_empty_generation_retires_only_its_previous_chunks(source_kb):
    """Confirmed empty extraction removes stale evidence but retains the original and other files' evidence."""
    kb, database = source_kb
    sources = [_source(kb.id, "one"), _source(kb.id, "two")]
    versions = await _register(kb.id, sources)
    await database.replace_all_document_chunks(
        [_batch(source, version) for source, version in zip(sources, versions, strict=True)]
    )
    admitted = (await _retry(kb.id, [versions[0]]))[0]
    assert (
        await database.publish_empty_source(
            version=admitted, s3_key=sources[0].object_key, source_file=sources[0].source_file, file_hash="a" * 64
        )
        == 1
    )
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [(row.document_id, row.state, row.chunk_count, row.published_generation) for row in rows] == [
        ("one", "empty", 0, None),
        ("two", "indexed", 1, versions[1].generation),
    ]
    assert rows[0].object_key == sources[0].object_key
    assert rows[0].original_filename == sources[0].original_filename
    assert rows[0].checksum_sha256 == sources[0].checksum_sha256
    assert await database.fetch_document_chunks("one") == []
    assert (await database.fetch_document_chunks("two"))[0].content == "Original searchable evidence"


async def test_failed_multi_source_write_preserves_published_chunks_and_source_states(source_kb):
    """An insert failure after chunk deletion must roll back both the whole rebuild and its custody outcomes."""
    kb, database = source_kb
    sources = [_source(kb.id, "one"), _source(kb.id, "two")]
    versions = await _register(kb.id, sources)
    await database.replace_all_document_chunks(
        [_batch(source, version) for source, version in zip(sources, versions, strict=True)]
    )
    admitted = await _retry(kb.id, versions)
    constraint = f"source_fault_{uuid4().hex}"
    async with database._pool.acquire() as conn:
        await conn.execute(
            f"ALTER TABLE kb_documents ADD CONSTRAINT {constraint} "
            f"CHECK (kb_id <> '{kb.id}'::uuid OR content <> 'Rejected insert') NOT VALID"
        )
    try:
        with pytest.raises(asyncpg.CheckViolationError, match=constraint):
            await database.replace_all_document_chunks(
                [
                    _batch(sources[0], admitted[0], content="Would have replaced original"),
                    _batch(sources[1], admitted[1], content="Rejected insert"),
                ]
            )
    finally:
        async with database._pool.acquire() as conn:
            await conn.execute(f"ALTER TABLE kb_documents DROP CONSTRAINT {constraint}")
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [
        (row.document_id, row.generation, row.published_generation, row.state, row.chunk_count) for row in rows
    ] == [
        (source.document_id, current.generation, original.generation, "queued", 1)
        for source, current, original in zip(sources, admitted, versions, strict=True)
    ]
    assert [(await database.fetch_document_chunks(source.document_id))[0].content for source in sources] == [
        "Original searchable evidence"
    ] * 2


async def test_rebuild_requires_active_sources_and_preserves_removal_tombstones(source_kb):
    """A full rebuild must retain active sources without forcing removed sources back into its snapshot."""
    kb, database = source_kb
    sources = [_source(kb.id, "one"), _source(kb.id, "two")]
    versions = await _register(kb.id, sources)
    await database.replace_all_document_chunks(
        [_batch(source, version) for source, version in zip(sources, versions, strict=True)]
    )
    with pytest.raises(SourceGenerationConflict, match="outside its generation snapshot"):
        await database.replace_all_document_chunks([_batch(sources[1], versions[1], content="Incomplete rebuild")])
    assert [(await database.fetch_document_chunks(source.document_id))[0].content for source in sources] == [
        "Original searchable evidence"
    ] * 2

    await database.retire_source(version=versions[0])
    admitted = (await _retry(kb.id, [versions[1]]))[0]
    assert await database.replace_all_document_chunks([_batch(sources[1], admitted, content="Rebuilt evidence")]) == 1
    assert await database.fetch_document_chunks("one") == []
    assert (await database.fetch_document_chunks("two"))[0].content == "Rebuilt evidence"
    async with get_async_session() as session:
        retired = (
            await session.execute(
                sa.select(KBSourceFileModel.state, KBSourceFileModel.published_generation).where(
                    KBSourceFileModel.kb_id == UUID(kb.id), KBSourceFileModel.document_id == "one"
                )
            )
        ).one()
    assert tuple(retired) == ("removed", None)
    with pytest.raises(SourceGenerationConflict, match="Source changed or was removed"):
        await _write(database, sources[0], versions[0])


async def test_incremental_replacement_preserves_other_source_and_citation_identity(source_kb):
    """Replacing one file cannot erase another file or change its stable citation IDs and creation time."""
    kb, database = source_kb
    sources = [_source(kb.id, "one"), _source(kb.id, "two")]
    versions = await _register(kb.id, sources)
    await database.replace_all_document_chunks(
        [_batch(source, version) for source, version in zip(sources, versions, strict=True)]
    )
    before_chunks = [await database.fetch_document_chunks(source.document_id) for source in sources]
    before_times = [(await database.get_document_info(source.document_id))["created_at"] for source in sources]
    admitted = (await _retry(kb.id, [versions[0]]))[0]
    await _write(database, sources[0], admitted, content="Updated evidence")
    after_chunks = [await database.fetch_document_chunks(source.document_id) for source in sources]
    after_times = [(await database.get_document_info(source.document_id))["created_at"] for source in sources]
    assert [chunk[0].id for chunk in after_chunks] == [chunk[0].id for chunk in before_chunks]
    assert after_times == before_times
    assert [chunk[0].content for chunk in after_chunks] == ["Updated evidence", "Original searchable evidence"]
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [(row.document_id, row.published_generation, row.chunk_count) for row in rows] == [
        ("one", admitted.generation, 1),
        ("two", versions[1].generation, 1),
    ]


async def test_partial_website_publication_preserves_failed_pages_and_is_atomic(source_kb, monkeypatch):
    """A successful page update must retain unavailable evidence; a write failure changes neither page."""
    kb, database = source_kb
    good = _source(kb.id, "good").model_copy(update={"source_file": "https://example.test/good"})
    failed = _source(kb.id, "failed").model_copy(update={"source_file": "https://example.test/unavailable"})
    await database.replace_all_document_chunks([_batch(good, None), _batch(failed, None)])
    preserved = await database.fetch_document_chunks(failed.document_id)
    await database.add_document_chunk_batches([_batch(good, None, content="Updated good page")])
    assert (await database.fetch_document_chunks(good.document_id))[0].content == "Updated good page"
    assert await database.fetch_document_chunks(failed.document_id) == preserved

    async def fail_insert(*args, **kwargs):
        raise RuntimeError("publication write failed")

    monkeypatch.setattr(database, "_insert_prepared_document_chunk_batch", fail_insert)
    with pytest.raises(RuntimeError, match="publication write failed"):
        await database.add_document_chunk_batches([_batch(good, None, content="Must never publish")])
    assert (await database.fetch_document_chunks(good.document_id))[0].content == "Updated good page"
    assert await database.fetch_document_chunks(failed.document_id) == preserved


@pytest.mark.parametrize("method", ["direct", "metadata"])
async def test_unfenced_chunk_deletion_cannot_bypass_managed_source_removal(source_kb, method):
    """Legacy chunk-only deletion cannot discard evidence behind the durable source owner's back."""
    kb, database = source_kb
    source = _source(kb.id, "original")
    version = (await _register(kb.id, [source]))[0]
    await _write(database, source, version)
    with pytest.raises(SourceGenerationConflict):
        if method == "direct":
            await database.delete_document_chunks("original")
        else:
            await database.delete_by_metadata({})
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [(row.state, row.published_generation, row.chunk_count) for row in rows] == [
        ("indexed", version.generation, 1)
    ]
    assert (await database.fetch_document_chunks("original"))[0].content == "Original searchable evidence"


async def test_untracked_website_rebuild_replaces_all_documents_atomically(source_kb):
    """Existing website indexing can replace its whole snapshot without inventing file-custody records."""
    kb, database = source_kb
    sources = [_source(kb.id, name) for name in ("obsolete", "original", "new-one", "new-two")]
    for source in sources[:2]:
        await _write(database, source, None)
    deleted = await database.replace_all_document_chunks(
        [_batch(source, None, content=f"New {source.document_id}") for source in sources[2:]]
    )
    assert deleted == 2
    assert await database.fetch_document_chunks("obsolete") == []
    assert await database.fetch_document_chunks("original") == []
    assert [(await database.fetch_document_chunks(source.document_id))[0].content for source in sources[2:]] == [
        "New new-one",
        "New new-two",
    ]
    assert await list_source_files(kb_id=UUID(kb.id)) == []


@pytest.mark.parametrize("source_count", [1, 128])
async def test_bulk_publication_database_round_trips_are_bounded(source_kb, monkeypatch, source_count):
    """Adding more sources must not add per-source lookup/delete/insert/update round trips."""
    kb, database = source_kb
    sources = [_source(kb.id, f"doc-{index:04}") for index in range(source_count)]
    versions = await _register(kb.id, sources)
    calls = []
    for name in ("fetch", "fetchval", "fetchrow", "execute", "executemany"):
        original = getattr(asyncpg.Connection, name)

        async def record(conn, query, *args, _name=name, _original=original, **kwargs):
            if query.lstrip().startswith(("SELECT", "WITH", "DELETE", "INSERT", "UPDATE")) and any(
                table in query for table in ("knowledge_bases", "kb_source_files", "kb_documents")
            ):
                calls.append((_name, query))
            return await _original(conn, query, *args, **kwargs)

        monkeypatch.setattr(asyncpg.Connection, name, record)
    await database.replace_all_document_chunks(
        [_batch(source, version) for source, version in zip(sources, versions, strict=True)]
    )
    assert len(calls) == 7, calls
    calls.clear()
    assert await database.source_inventory_is_complete() is True
    assert len(calls) == 1 and calls[0][1].lstrip().startswith("WITH"), calls
    rows = await list_source_files(kb_id=UUID(kb.id), limit=1000)
    assert len(rows) == source_count
    assert all(row.state == "indexed" and row.chunk_count == 1 for row in rows)


async def test_full_rebuild_publishes_empty_sources_and_deactivates_only_an_empty_index(source_kb):
    """Empty files remain in custody and cannot block a mixed rebuild or leave an empty KB searchable."""
    kb, database = source_kb
    sources = [_source(kb.id, "one"), _source(kb.id, "two")]
    versions = await _register(kb.id, sources)
    await database.replace_all_document_chunks(
        [_batch(source, version) for source, version in zip(sources, versions, strict=True)]
    )
    async with get_async_session() as session:
        before_config = await session.scalar(
            sa.text("SELECT config FROM knowledge_bases WHERE id = :id"), {"id": UUID(kb.id)}
        )
    admitted = await _retry(kb.id, versions)
    mixed = [replace(_batch(sources[0], admitted[0]), chunks=[], embeddings=[]), _batch(sources[1], admitted[1])]
    assert await database.replace_all_document_chunks(mixed) == 2
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [(row.document_id, row.state, row.chunk_count, row.published_generation) for row in rows] == [
        ("one", "empty", 0, None),
        ("two", "indexed", 1, admitted[1].generation),
    ]
    async with get_async_session() as session:
        assert (
            await session.scalar(sa.text("SELECT is_active FROM knowledge_bases WHERE id = :id"), {"id": UUID(kb.id)})
            is True
        )
    all_empty = [
        replace(_batch(source, version), chunks=[], embeddings=[])
        for source, version in zip(sources, admitted, strict=True)
    ]
    assert await database.replace_all_document_chunks(all_empty) == 1
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [(row.document_id, row.state, row.chunk_count, row.published_generation) for row in rows] == [
        ("one", "empty", 0, None),
        ("two", "empty", 0, None),
    ]
    assert [row.object_key for row in rows] == [source.object_key for source in sources]
    assert await database.document_count() == 0
    assert await database.source_inventory_is_complete() is True
    async with get_async_session() as session:
        after = (
            await session.execute(
                sa.text("SELECT config, is_active, source_index_empty FROM knowledge_bases WHERE id = :id"),
                {"id": UUID(kb.id)},
            )
        ).one()
    assert tuple(after) == (before_config, False, True)
    with pytest.raises(
        SourceGenerationConflict, match="Initial sources cannot be admitted to a published knowledge base"
    ):
        await admit_initial_source_files(
            kb_id=UUID(kb.id), sources=sources, processing_fingerprint=build_kb_cache_fingerprint(kb)
        )
    managed = await load_knowledge_base_without_initialization(kb.id, include_empty=True)
    assert managed is not None and managed.source_index_empty is True and managed._initialized is False
    assert await load_knowledge_base_without_initialization(kb.id) is None
    await kb_registry.register(kb, auto_initialize=False)
    try:
        # A previously cached runtime cannot bypass the published row's state.
        assert await load_knowledge_base_for_runtime(kb.id) is None
        assert await load_knowledge_base_by_name(kb.name) is None
        assert await list_knowledge_bases(kb_ids=[kb.id], include_unavailable=True) == []
    finally:
        kb_registry.unregister(kb.id, kb.name)
    async with get_async_session() as session:
        await session.execute(sa.text("UPDATE knowledge_bases SET available=FALSE WHERE id=:id"), {"id": UUID(kb.id)})
        await session.commit()
    recovered = (await _retry(kb.id, [admitted[1]]))[0]
    await _write(database, sources[1], recovered, content="Recovered evidence")
    async with get_async_session() as session:
        after = (
            await session.execute(
                sa.text("SELECT config, is_active, source_index_empty, available FROM knowledge_bases WHERE id=:id"),
                {"id": UUID(kb.id)},
            )
        ).one()
    assert tuple(after) == (before_config, True, False, False)
    assert (await database.fetch_document_chunks("two"))[0].content == "Recovered evidence"
    assert await load_knowledge_base_for_runtime(kb.id) is None


async def test_source_publication_cannot_make_provisional_creation_manageable(source_kb):
    """A creation worker's chunks cannot publish its provisional KB before its lifecycle owner does."""
    kb, database = source_kb
    async with get_async_session() as session:
        await session.execute(sa.text("UPDATE knowledge_bases SET is_active=FALSE WHERE id=:id"), {"id": UUID(kb.id)})
        await session.commit()
    source = _source(kb.id, "provisional")
    version = (await _register(kb.id, [source]))[0]
    await _write(database, source, version)
    assert await load_knowledge_base_without_initialization(kb.id, include_empty=True) is None
    provisional = await KnowledgeBase.load_from_database(kb.id, include_inactive=True)
    assert provisional is not None and provisional.source_index_empty is False
    assert (await database.fetch_document_chunks(source.document_id))[0].content == "Original searchable evidence"
    async with get_async_session() as session:
        assert (
            await session.scalar(sa.text("SELECT is_active FROM knowledge_bases WHERE id=:id"), {"id": UUID(kb.id)})
            is False
        )


async def test_system_catalog_preserves_empty_recovery_until_the_spec_is_removed(source_kb, processing_tool_catalog):
    """Bootstrap cannot expose a known empty index or turn availability back on; removed specs stay hidden."""
    kb, database = source_kb
    source = _source(kb.id, "empty")
    version = (await _register(kb.id, [source]))[0]
    await database.publish_empty_source(
        version=version, s3_key=source.object_key, source_file=source.source_file, file_hash="a" * 64
    )
    async with get_async_session() as session:
        await session.execute(sa.text("UPDATE knowledge_bases SET available=FALSE WHERE id=:id"), {"id": UUID(kb.id)})
        config = await session.scalar(sa.text("SELECT config FROM knowledge_bases WHERE id=:id"), {"id": UUID(kb.id)})
        await session.commit()
    db = await get_database()
    spec = SystemKBSpec(id=kb.id, name=kb.name, description=kb.description, agents=(), config=config)
    result = await sync_system_kb_catalog(db, specs=[spec])
    assert result["kbs_upserted"] == 1
    managed = await load_knowledge_base_without_initialization(kb.id, include_empty=True)
    assert managed is not None and managed.source_index_empty is True and managed.available is False
    assert await load_knowledge_base_for_runtime(kb.id, include_unavailable=True) is None
    assert (await sync_system_kb_catalog(db, specs=[]))["kbs_deactivated"] == 1
    assert await load_knowledge_base_without_initialization(kb.id, include_empty=True) is None
    assert [(row.document_id, row.state) for row in await list_source_files(kb_id=UUID(kb.id))] == [("empty", "empty")]


@pytest.mark.parametrize(
    "publication",
    [
        "ready-main-agent",
        "ready-no-main-agent",
        "stale-status",
        "stale-time",
        "wrong-protocol",
        "empty-published",
        "no-chunks",
    ],
)
async def test_website_publication_obeys_persisted_fences_and_preserves_pause(source_kb, publication):
    """Only the exact provisional website snapshot publishes; an empty published KB cannot become creation again."""
    kb, database = source_kb
    await kb.save_to_database(is_active=False)
    if publication != "no-chunks":
        await _write(database, _source(kb.id, "website"), None)
    agent_id = str(uuid4())
    async with get_async_session() as session:
        if publication != "ready-no-main-agent":
            session.add(Agent(id=agent_id, name="MainAgent", is_system_agent=True))
        await session.execute(
            sa.text(
                "UPDATE knowledge_bases SET available=FALSE, source_index_empty=:empty, "
                "config=jsonb_set(config, '{source_config}', CAST(:website AS jsonb)), "
                "updated_at=CURRENT_TIMESTAMP WHERE id=:id"
            ),
            {
                "id": UUID(kb.id),
                "empty": publication == "empty-published",
                "website": json.dumps(
                    {
                        "processing_status": "queued" if publication == "stale-status" else "publish_pending",
                        "website": {
                            "provisional_publication_protocol": "older-protocol"
                            if publication == "wrong-protocol"
                            else WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
                        },
                    }
                ),
            },
        )
        observed_at = await session.scalar(
            sa.text("SELECT updated_at FROM knowledge_bases WHERE id=:id"), {"id": UUID(kb.id)}
        )
        await session.commit()
    try:
        published = await publish_provisional_website_ingestion(
            kb.id,
            expected_status="publish_pending",
            expected_updated_at=observed_at - timedelta(seconds=1) if publication == "stale-time" else observed_at,
            required_protocol=WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
        )
        expected = publication.startswith("ready-")
        assert published is expected
        async with get_async_session() as session:
            row = (
                await session.execute(
                    sa.text(
                        "SELECT is_active, source_index_empty, available, "
                        "config->'source_config'->>'processing_status' AS status "
                        "FROM knowledge_bases WHERE id=:id"
                    ),
                    {"id": UUID(kb.id)},
                )
            ).one()
            assignments = await session.scalar(
                sa.text("SELECT count(*) FROM agent_knowledge_bases WHERE knowledge_base_id=:id AND is_active"),
                {"id": UUID(kb.id)},
            )
        assert tuple(row) == (
            expected,
            publication == "empty-published",
            False,
            "ready" if expected else "queued" if publication == "stale-status" else "publish_pending",
        )
        assert assignments == (1 if publication == "ready-main-agent" else 0)
    finally:
        async with get_async_session() as session:
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.commit()


async def test_processing_settings_change_rejects_old_work_but_preserves_unrelated_settings(source_kb):
    """Work admitted under old settings cannot replace evidence after settings change; labels and pause survive."""
    kb, database = source_kb
    source = _source(kb.id, "original")
    original = (await _register(kb.id, [source]))[0]
    await _write(database, source, original)
    admitted = (await _retry(kb.id, [original]))[0]
    initial_fingerprint = build_kb_cache_fingerprint(kb)
    kb.chunk_size = 256
    new_fingerprint = build_kb_cache_fingerprint(kb)
    assert new_fingerprint != initial_fingerprint
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "UPDATE knowledge_bases SET config = config || CAST(:settings AS jsonb), "
                "description = 'Current user description', is_active = FALSE WHERE id = :id"
            ),
            {
                "id": UUID(kb.id),
                "settings": json.dumps({"chunk_size": 256, "cache_fingerprint": new_fingerprint, "tags": ["current"]}),
            },
        )
        await session.commit()
    with pytest.raises(SourceGenerationConflict, match="Processing settings changed"):
        await database.replace_all_document_chunks([_batch(source, admitted, content="Forbidden old-settings rebuild")])
    assert (await database.fetch_document_chunks(source.document_id))[0].content == "Original searchable evidence"
    row = (await list_source_files(kb_id=UUID(kb.id)))[0]
    assert (row.state, row.processing_fingerprint, row.published_generation) == (
        "queued",
        initial_fingerprint,
        original.generation,
    )
    current = (await _retry(kb.id, [admitted]))[0]
    await _write(database, source, current, content="New-settings evidence")
    row = (await list_source_files(kb_id=UUID(kb.id)))[0]
    assert (row.state, row.processing_fingerprint, row.published_generation) == (
        "indexed",
        new_fingerprint,
        current.generation,
    )
    async with get_async_session() as session:
        persisted = (
            await session.execute(
                sa.text("SELECT config, description, is_active FROM knowledge_bases WHERE id = :id"),
                {"id": UUID(kb.id)},
            )
        ).one()
    assert persisted.config["chunk_size"] == 256
    assert persisted.config["tags"] == ["current"]
    assert (persisted.description, persisted.is_active) == ("Current user description", False)


async def test_managed_inventory_ignores_unpublished_sources_and_rejects_untracked_writes(source_kb):
    """Pending/failed uploads retain usable evidence; a managed KB cannot accept a chunk-only new file."""
    kb, database = source_kb
    assert await database.source_inventory_is_complete() is None
    sources = [_source(kb.id, "original"), _source(kb.id, "empty")]
    versions = await _register(kb.id, sources)
    await _write(database, sources[0], versions[0])
    await database.publish_empty_source(
        version=versions[1], s3_key=sources[1].object_key, source_file=sources[1].source_file, file_hash="a" * 64
    )
    await _retry(kb.id, [versions[0]])
    await _register(kb.id, [_source(kb.id, "failed-new")])
    async with get_async_session() as session:
        await session.execute(
            sa.update(KBSourceFileModel)
            .where(KBSourceFileModel.kb_id == UUID(kb.id), KBSourceFileModel.document_id == "failed-new")
            .values(state="failed")
        )
        await session.commit()
    assert await database.source_inventory_is_complete() is True
    kb.source_paths = ["obsolete/config/path.pdf"]
    assert await kb._cache_covers_source_paths() is True
    with pytest.raises(SourceGenerationConflict, match="Source changed or was removed"):
        await _write(database, _source(kb.id, "untracked-new"), None)
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [(row.document_id, row.state, row.chunk_count) for row in rows] == [
        ("empty", "empty", 0),
        ("failed-new", "failed", 0),
        ("original", "queued", 1),
    ]
    assert (await database.fetch_document_chunks("original"))[0].content == "Original searchable evidence"
    current = next(row for row in rows if row.document_id == "original")
    removed = await database.retire_source(
        version=SourceVersion(document_id=current.document_id, generation=current.generation)
    )
    assert removed.chunks_deleted == 1
    assert await database.source_inventory_is_complete() is True
    assert await kb._cache_covers_source_paths() is True
    async with get_async_session() as session:
        assert (
            await session.scalar(sa.text("SELECT is_active FROM knowledge_bases WHERE id = :id"), {"id": UUID(kb.id)})
            is False
        )


@pytest.mark.parametrize(
    "corruption", ["missing", "untracked", "wrong_key", "wrong_source", "wrong_hash", "unpublished"]
)
async def test_inventory_completeness_detects_corrupted_published_projection(source_kb, corruption):
    """A cache cannot be accepted after chunks cease to represent its exact published originals."""
    kb, database = source_kb
    source = _source(kb.id, "original")
    version = (await _register(kb.id, [source]))[0]
    await _write(database, source, version)
    assert await database.source_inventory_is_complete() is True
    async with get_async_session() as session:
        if corruption == "missing":
            query = "DELETE FROM kb_documents WHERE kb_id = :id"
        elif corruption == "untracked":
            query = "UPDATE kb_documents SET document_id = 'unknown' WHERE kb_id = :id"
        elif corruption == "wrong_key":
            query = "UPDATE kb_documents SET s3_key = 'knowledge_bases/unowned/other.pdf' WHERE kb_id = :id"
        elif corruption == "wrong_source":
            query = "UPDATE kb_documents SET source_file = 'other.pdf' WHERE kb_id = :id"
        elif corruption == "wrong_hash":
            query = "UPDATE kb_documents SET file_hash = repeat('b',64) WHERE kb_id = :id"
        else:
            query = "UPDATE kb_source_files SET published_generation = NULL WHERE kb_id = :id"
        await session.execute(sa.text(query), {"id": UUID(kb.id)})
        await session.commit()
    assert await database.source_inventory_is_complete() is False
    assert await kb._cache_covers_source_paths() is False


async def test_custody_migration_refuses_data_loss_and_reverses_only_empty_inventory(source_kb):
    """A downgrade cannot discard originals; the empty-table upgrade/downgrade remains executable."""
    kb, _database = source_kb
    source = _source(kb.id, "retained")
    await _register(kb.id, [source])
    migration = importlib.import_module("migrations.versions.0252_kb_source_file_custody")
    async with get_async_session() as session:
        connection = await session.connection()

        def refuse_downgrade(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                migration.downgrade()

        with pytest.raises(RuntimeError, match="cannot downgrade a populated source inventory"):
            await connection.run_sync(refuse_downgrade)
        await session.rollback()
    assert [row.document_id for row in await list_source_files(kb_id=UUID(kb.id))] == ["retained"]
    async with get_async_session() as session:
        await session.execute(sa.delete(KBSourceFileModel).where(KBSourceFileModel.kb_id == UUID(kb.id)))
        connection = await session.connection()

        def roundtrip(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                migration.downgrade()
                migration.upgrade()
            schema = sa.inspect(sync_conn)
            assert schema.get_pk_constraint("kb_source_files")["constrained_columns"] == ["kb_id", "document_id"]
            assert schema.get_foreign_keys("kb_source_files")[0]["options"]["ondelete"] == "CASCADE"

        await connection.run_sync(roundtrip)
        await session.rollback()  # Transactional DDL also restores this test's retained row.
    assert [row.document_id for row in await list_source_files(kb_id=UUID(kb.id))] == ["retained"]


async def test_empty_index_migration_preserves_recovery_and_does_not_infer_legacy_state(source_kb):
    """Rollback refuses to erase a recovery marker; legacy inactive rows are never inferred as published."""
    kb, database = source_kb
    source = _source(kb.id, "empty")
    version = (await _register(kb.id, [source]))[0]
    await database.publish_empty_source(
        version=version, s3_key=source.object_key, source_file=source.source_file, file_hash="a" * 64
    )
    migration = importlib.import_module("migrations.versions.0253_kb_empty_index_management")
    async with get_async_session() as session:
        connection = await session.connection()

        def refuse_downgrade(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                migration.downgrade()

        with pytest.raises(RuntimeError, match="cannot downgrade while empty indices are managed"):
            await connection.run_sync(refuse_downgrade)
        await session.rollback()
    managed = await load_knowledge_base_without_initialization(kb.id, include_empty=True)
    assert managed is not None and managed.source_index_empty is True
    async with get_async_session() as session:
        with pytest.raises(sa.exc.IntegrityError, match="ck_knowledge_bases_empty_index_inactive"):
            await session.execute(
                sa.text("UPDATE knowledge_bases SET is_active=TRUE WHERE id=:id"), {"id": UUID(kb.id)}
            )
        await session.rollback()
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE knowledge_bases SET source_index_empty=FALSE WHERE id=:id"), {"id": UUID(kb.id)}
        )
        connection = await session.connection()

        def roundtrip(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                migration.downgrade()
                migration.upgrade()
            assert sync_conn.execute(
                sa.text("SELECT is_active, source_index_empty FROM knowledge_bases WHERE id=:id"), {"id": UUID(kb.id)}
            ).one() == (False, False)

        await connection.run_sync(roundtrip)
        await session.rollback()
    managed = await load_knowledge_base_without_initialization(kb.id, include_empty=True)
    assert managed is not None and managed.source_index_empty is True
    assert [(row.document_id, row.state) for row in await list_source_files(kb_id=UUID(kb.id))] == [("empty", "empty")]


async def test_replacement_migration_refuses_to_discard_pending_or_failed_intent(source_kb):
    """Rollback cannot turn a retained replacement retry into an unrelated file addition."""
    kb, database = source_kb
    incumbent = _source(kb.id, "incumbent")
    original = (await _register(kb.id, [incumbent]))[0]
    await _write(database, incumbent, original)
    candidate = _source(kb.id, "replacement")
    async with get_async_session() as session:
        version = (
            await register_source_files_in_session(
                session, kb_id=UUID(kb.id), sources=[candidate], state="queued", replacement=original
            )
        )[0]
        await session.commit()
    migration = importlib.import_module("migrations.versions.0255_kb_source_replacement")
    for state in ("queued", "failed"):
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE kb_source_files SET state=:state WHERE kb_id=:id AND document_id='replacement'"),
                {"id": UUID(kb.id), "state": state},
            )
            await session.commit()
            connection = await session.connection()

            def refuse_downgrade(sync_conn):
                with Operations.context(MigrationContext.configure(sync_conn)):
                    migration.downgrade()

            with pytest.raises(
                RuntimeError, match="cannot downgrade while retained sources have unresolved replacement intent"
            ):
                await connection.run_sync(refuse_downgrade)
            await session.rollback()
        record = next(row for row in await list_source_files(kb_id=UUID(kb.id)) if row.document_id == "replacement")
        assert (record.state, record.replaces_document_id, record.replaces_generation) == (
            state,
            incumbent.document_id,
            original.generation,
        )
    await database.retire_source(version=version)
    async with get_async_session() as session:
        connection = await session.connection()

        def roundtrip(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                migration.downgrade()
                migration.upgrade()
            assert sync_conn.execute(
                sa.text(
                    "SELECT state, replaces_document_id FROM kb_source_files "
                    "WHERE kb_id=:id AND document_id='replacement'"
                ),
                {"id": UUID(kb.id)},
            ).one() == ("removed", None)

        await connection.run_sync(roundtrip)
        await session.rollback()
    assert (await database.fetch_document_chunks(incumbent.document_id))[0].content == "Original searchable evidence"
