"""Initial creation retains exact originals and publishes fenced, per-file outcomes.

Real parsers, chunking, source custody, and vector writes own these assertions.
Deterministic storage/provider boundaries isolate lifecycle correctness from
the separate live quality and latency evaluation.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
import sqlalchemy as sa

from app.asgi import app
from app.endpoints import document_viewer
from app.middleware.auth0_middleware import get_current_user
from framework.database.connection import _tenant_database_registry, get_async_session, get_database
from framework.database.tenant_provisioning import TenantProvisioner
from framework.knowledge import kb_registry
from framework.knowledge.creation_runtime import rebuild_provisional_kb
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint
from framework.knowledge.knowledge_base import KnowledgeBase, _document_id_for_source_identity
from framework.knowledge.source_files import (
    SourceFileInput,
    SourceGenerationConflict,
    SourceVersion,
    admit_initial_source_files,
    advance_source_generations_in_session,
    list_source_files,
)
from framework.services.s3_service import build_s3_key
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.session_database import clone_migrated_tenant

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def disposable_processing_tenant():
    """Keep creation's canonical MainAgent independent from other modules' bootstraps."""
    tenant = f"source-creation-{uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await clone_migrated_tenant(tenant)
    try:
        yield tenant
    finally:
        entry = _tenant_database_registry.detach_for_testing(tenant)
        if entry is not None:
            await entry.close()
        result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
        assert result.database_dropped


def _stage(kb, tmp_path, inputs):
    sources = {}
    for index, (filename, payload) in enumerate(inputs):
        path = tmp_path / f"staged-{index}{Path(filename).suffix}"
        path.write_bytes(payload)
        object_key = build_s3_key("knowledge_bases", kb.id, path.name)
        sources[str(path)] = SourceFileInput(
            document_id=_document_id_for_source_identity(object_key),
            source_file=object_key,
            object_key=object_key,
            original_filename=filename,
            media_type="application/pdf" if path.suffix == ".pdf" else "text/plain",
            size_bytes=len(payload),
            checksum_sha256=hashlib.sha256(payload).hexdigest(),
        )
    return sources


@pytest.fixture
def pipeline(monkeypatch):

    from framework.knowledge.sources.image_text import PdfRegionImageTextConfig

    monkeypatch.setattr(
        "app.endpoints.knowledge_bases.create_from_files.default_file_image_text_config",
        AsyncMock(return_value=PdfRegionImageTextConfig(model="anthropic/claude-sonnet-4-6")),
    )
    stored = {}
    uploads = []
    embedding_calls = []
    downloads = []

    async def upload(*, kb_id, local_file_path, original_filename):
        object_key = build_s3_key("knowledge_bases", kb_id, Path(local_file_path).name)
        stored[object_key] = Path(local_file_path).read_bytes()
        uploads.append((object_key, original_filename))
        return object_key

    async def embed(_self, documents, batch_size=256):
        embedding_calls.append(list(documents))
        return [[0.1] * 1536 for _ in documents]

    async def upload_bytes(content, file_type, *parts, metadata=None, content_type=None):
        object_key = build_s3_key(file_type, *parts)
        stored[object_key] = content
        return object_key

    async def upload_bytes_if_absent(content, object_key, *, content_type):
        if object_key in stored:
            return False
        stored[object_key] = content
        return True

    async def download_bytes(object_key, *, max_bytes):
        assert len(stored[object_key]) <= max_bytes
        return stored[object_key]

    async def list_files(prefix, *, max_keys):
        return [{"key": key} for key in stored if key.startswith(prefix)][:max_keys]

    async def metadata(object_key):
        return {"size": len(stored[object_key])}

    async def download(object_key, *, local_file_path=None, return_content=False):
        if return_content:
            return stored[object_key]
        path = Path(local_file_path)
        path.write_bytes(stored[object_key])
        downloads.append(path)
        return str(path)

    async def delete(object_key):
        stored.pop(object_key, None)
        return True

    async def delete_kb_files(kb_id):
        keys = [key for key in stored if key.startswith(f"knowledge_bases/{kb_id}/")]
        for key in keys:
            del stored[key]
        return len(keys)

    storage = SimpleNamespace(
        upload_kb_file=upload,
        upload_bytes=upload_bytes,
        upload_bytes_if_absent=upload_bytes_if_absent,
        download_bytes=download_bytes,
        list_files=list_files,
        get_file_metadata=metadata,
        download_file=download,
        delete_file=delete,
        delete_kb_files=delete_kb_files,
    )
    monkeypatch.setattr("framework.services.s3_service.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr("framework.knowledge.source_text.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr("framework.knowledge.sources.image_text_cache.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    return SimpleNamespace(
        stored=stored, uploads=uploads, embeddings=embedding_calls, downloads=downloads, storage=storage
    )


async def _snapshot(kb_id):
    async with get_async_session() as session:
        row = (
            (
                await session.execute(
                    sa.text("SELECT is_active, config, description FROM knowledge_bases WHERE id=:id"),
                    {"id": UUID(kb_id)},
                )
            )
            .mappings()
            .one()
        )
    return dict(row)


@pytest.mark.parametrize("include_pdf", [False, True])
async def test_standard_upload_creation_retains_every_original_for_management_preview_and_download(
    processing_tenant, pipeline, tmp_path, monkeypatch, include_pdf
):
    """The default HTTP form must not publish an index without manageable originals."""
    monkeypatch.chdir(tmp_path)
    principal = authenticated_principal_fixture(
        user_id="auth0|upload-owner", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )

    async def user():
        return principal

    async def metadata(key):
        return {"size": len(pipeline.stored[key])}

    async def original_bytes(key, *, return_content):
        assert return_content is True
        return pipeline.stored[key]

    monkeypatch.setattr(
        document_viewer,
        "get_s3_service",
        lambda _tenant: SimpleNamespace(get_file_metadata=metadata, download_file=original_bytes),
    )
    inputs = [
        ("Supplier résumé.txt", b"Supplier incident plans must cover recovery.", "text/plain"),
        ("Supplier résumé.txt", b"Procurement records must identify the supplier risk owner.", "text/plain"),
        ("Empty notes.txt", b"  \n", "text/plain"),
    ]
    if include_pdf:
        inputs.append(("Unreadable tables.pdf", b"not a PDF", "application/pdf"))
    else:
        from framework.services.tenant_llm_service import TenantModelPolicyError

        monkeypatch.setattr(
            "app.endpoints.knowledge_bases.create_from_files.default_file_image_text_config",
            AsyncMock(side_effect=TenantModelPolicyError("No vision models available")),
        )
    app.dependency_overrides[get_current_user] = user
    kb_id = None
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/v1/knowledge-bases",
                files=[("files", item) for item in inputs],
                data={
                    "name": "Managed standard upload",
                    "description": "Owned upload regression",
                    "enable_llm_enrichment": "false",
                    "vector_db_type": "pgvector",
                },
            )
            assert response.status_code == 201, response.text
            payload = response.json()
            assert (payload["name"], payload["file_count"], payload["files_without_readable_content"]) == (
                "Managed standard upload",
                len(inputs),
                ["Empty notes.txt"],
            )
            kb_id = payload["id"]
            sources = await client.get(f"/api/v1/knowledge-bases/{kb_id}/sources")
            assert sources.status_code == 200, sources.text
            inventory = sources.json()
            assert inventory["kb_id"] == kb_id
            assert (inventory["total_count"], inventory["processing_count"], inventory["has_more"]) == (
                len(inputs),
                0,
                False,
            )
            rows = await list_source_files(kb_id=UUID(kb_id))
            assert sorted(row.state for row in rows) == sorted(
                ["empty", "indexed", "indexed"] + (["failed"] if include_pdf else [])
            )
            assert len({row.document_id for row in rows}) == len(inputs)
            assert sum(row.chunk_count for row in rows) == 2
            for filename, content, media_type in inputs:
                source = next(
                    row
                    for row in rows
                    if row.original_filename == filename and row.checksum_sha256 == hashlib.sha256(content).hexdigest()
                )
                assert source.size_bytes == len(content)
                assert source.media_type == media_type
                params = {"source": "knowledge_base", "kb_id": kb_id, "document_id": source.document_id}
                preview = await client.get("/api/v1/documents/viewer", params=params)
                assert preview.status_code == 200, preview.text
                assert preview.json()["filename"] == filename
                download = await client.get("/api/v1/documents/download", params=params)
                assert download.status_code == 200, download.text
                assert download.content == content
            snapshot = await _snapshot(kb_id)
            assert snapshot["is_active"] is True
            assert snapshot["config"]["source_paths"] == []
            assert snapshot["config"]["chunkless_source_paths"] == []
            if include_pdf:
                assert snapshot["config"]["source_config"]["file"]["image_text"]["version"] == "pdf-region-v2"
                assert (
                    snapshot["config"]["source_config"]["file"]["image_text"]["model"] == "anthropic/claude-sonnet-4-6"
                )
            else:
                assert snapshot["config"]["source_config"] == {"processing_status": "ready"}
            fresh = await KnowledgeBase.load_from_database(kb_id)
            assert fresh is not None
            try:
                assert await fresh.vector_db.document_count() == 2
            finally:
                await fresh.close()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        if kb_id is not None:
            registered = kb_registry.unregister(kb_id, "Managed standard upload")
            if registered is not None:
                await registered.close()
            async with get_async_session() as session:
                await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id=:id"), {"id": UUID(kb_id)})
                await session.commit()


async def test_mixed_creation_retains_every_original_and_batches_content_and_optional_vectors(
    source_kb, tmp_path, pipeline
):
    """Duplicate display names and malformed/empty files survive a successful mixed build."""
    kb, database = source_kb
    kb.kb_metadata = {"department": "Procurement"}
    kb.multi_vector_fields = ["department"]
    await kb.save_to_database(is_active=False)
    sources = _stage(
        kb,
        tmp_path,
        [
            ("_Supplier résumé [final].txt", b"Supplier incident plans must cover recovery and improvement."),
            ("_Supplier résumé [final].txt", b"Procurement records must identify the supplier risk owner."),
            ("Empty notes.txt", b"  \n"),
            ("Unreadable tables.pdf", b"not a PDF"),
        ],
    )
    indexed = await rebuild_provisional_kb(kb, file_sources=sources)
    expected = list(sources.values())
    rows = {row.document_id: row for row in await list_source_files(kb_id=UUID(kb.id))}
    assert indexed == {source.document_id for source in expected[:2]}
    assert [rows[source.document_id].state for source in expected] == ["indexed", "indexed", "empty", "failed"]
    assert [rows[source.document_id].chunk_count for source in expected] == [1, 1, 0, 0]
    assert rows[expected[3].document_id].error_message == "The file could not be read. Upload a valid copy."
    assert rows[expected[2].document_id].published_generation is None
    for path, source in sources.items():
        row = rows[source.document_id]
        assert row.model_dump(include=set(SourceFileInput.model_fields)) == source.model_dump()
        assert pipeline.stored[source.object_key] == Path(path).read_bytes()
    assert pipeline.uploads == [(source.object_key, source.original_filename) for source in expected]
    assert len(pipeline.embeddings) == 1
    assert pipeline.embeddings[0] == [
        "Supplier incident plans must cover recovery and improvement.",
        "Procurement records must identify the supplier risk owner.",
        "Procurement",
        "Procurement",
    ]
    snapshot = await _snapshot(kb.id)
    assert snapshot["is_active"] is False
    assert snapshot["config"]["source_paths"] == []
    assert snapshot["config"]["chunkless_source_paths"] == []
    async with database._pool.acquire() as conn:
        chunks = await conn.fetch(
            "SELECT document_id, source_file, s3_key, file_hash, chunk_metadata, "
            "department_embedding IS NOT NULL AS optional_vector FROM kb_documents WHERE kb_id=$1 "
            "ORDER BY document_id",
            kb.id,
        )
    assert len(chunks) == 2
    for chunk in chunks:
        original = next(source for source in expected if source.document_id == chunk["document_id"])
        metadata = json.loads(chunk["chunk_metadata"])
        assert chunk["source_file"] == original.source_file == chunk["s3_key"]
        assert chunk["file_hash"] == original.checksum_sha256
        assert chunk["optional_vector"] is True
        assert metadata["file_name"] == metadata["original_filename"] == original.original_filename
        assert metadata["kb_cache_fingerprint"] == rows[original.document_id].processing_fingerprint


async def test_completed_creation_resumes_without_storage_or_provider_work(source_kb, tmp_path, pipeline):
    """A crash after publication but before operation checkpointing cannot repeat provider charges."""
    kb, _database = source_kb
    await kb.save_to_database(is_active=False)
    sources = _stage(
        kb, tmp_path, [("_Final résumé.txt", b"A supplier must maintain recovery plans."), ("Empty.txt", b"")]
    )
    first = await rebuild_provisional_kb(kb, file_sources=sources)
    originals = await list_source_files(kb_id=UUID(kb.id))
    before = await _snapshot(kb.id)
    fresh = await KnowledgeBase.load_from_database(kb.id, include_inactive=True)
    assert fresh is not None
    try:
        resumed = await rebuild_provisional_kb(fresh, file_sources=sources)
        assert resumed == first
        assert await list_source_files(kb_id=UUID(kb.id)) == originals
        assert await _snapshot(kb.id) == before
        assert len(pipeline.uploads) == 2
        assert len(pipeline.embeddings) == 1
    finally:
        await fresh.close()


async def test_provider_failure_retains_all_originals_and_retry_clears_only_its_failures(
    source_kb, tmp_path, pipeline, monkeypatch
):
    kb, database = source_kb
    await kb.save_to_database(is_active=False)
    sources = _stage(
        kb, tmp_path, [("Supplier.txt", b"Supplier recovery evidence"), ("Risk.txt", b"Risk owner evidence")]
    )
    original_embed = LiteLLMEmbedder.embed_documents

    async def unavailable(_self, _documents, batch_size=256):
        raise RuntimeError("provider key=do-not-expose")

    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", unavailable)
    with pytest.raises(RuntimeError, match="provider key"):
        await rebuild_provisional_kb(kb, file_sources=sources)
    rows = await list_source_files(kb_id=UUID(kb.id))
    assert [row.state for row in rows] == ["failed", "failed"]
    assert {row.error_message for row in rows} == {"File processing could not finish. Retry processing."}
    assert len(pipeline.stored) == 2
    assert await database.document_count() == 0
    assert (await _snapshot(kb.id))["is_active"] is False
    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", original_embed)
    indexed = await rebuild_provisional_kb(kb, file_sources=sources)
    assert indexed == {source.document_id for source in sources.values()}
    retried = await list_source_files(kb_id=UUID(kb.id))
    assert [row.state for row in retried] == ["indexed", "indexed"]
    assert [row.generation for row in retried] == [row.generation for row in rows]
    assert all(row.error_message is None for row in retried)


async def test_changed_original_is_rejected_before_upload_or_embedding(source_kb, tmp_path, pipeline):
    kb, database = source_kb
    await kb.save_to_database(is_active=False)
    sources = _stage(kb, tmp_path, [("Original.txt", b"Original")])
    Path(next(iter(sources))).write_bytes(b"Modified")  # Same size; checksum must detect the change.
    with pytest.raises(SourceGenerationConflict, match="checksum differs"):
        await rebuild_provisional_kb(kb, file_sources=sources)
    assert pipeline.uploads == pipeline.embeddings == []
    assert await database.document_count() == 0
    row = (await list_source_files(kb_id=UUID(kb.id)))[0]
    assert row.state == "failed"


async def test_source_changed_during_provider_work_rolls_back_every_document(
    source_kb, tmp_path, pipeline, monkeypatch
):
    """Publication validates even the empty member; no sibling may leak out first."""
    kb, database = source_kb
    await kb.save_to_database(is_active=False)
    sources = _stage(kb, tmp_path, [("Readable.txt", b"Supplier evidence"), ("Empty.txt", b"  ")])
    original_embed = LiteLLMEmbedder.embed_documents

    async def modify_during_embed(self, documents, batch_size=256):
        Path(list(sources)[1]).write_bytes(b"xx")
        return await original_embed(self, documents, batch_size)

    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", modify_during_embed)
    with pytest.raises(SourceGenerationConflict, match="checksum differs"):
        await rebuild_provisional_kb(kb, file_sources=sources)
    assert await database.document_count() == 0
    assert len(pipeline.stored) == 2
    assert [row.state for row in await list_source_files(kb_id=UUID(kb.id))] == ["failed", "failed"]


async def test_new_source_generation_during_embedding_rolls_back_the_whole_creation_batch(
    source_kb, tmp_path, pipeline, monkeypatch
):
    """Publication is one transaction; a stale sibling cannot leave the first document indexed."""
    kb, database = source_kb
    await kb.save_to_database(is_active=False)
    sources = _stage(kb, tmp_path, [("Supplier.txt", b"Supplier evidence"), ("Risk.txt", b"Risk evidence")])
    changed_id = list(sources.values())[1].document_id
    original_embed = LiteLLMEmbedder.embed_documents
    advanced = []

    async def retry_during_embed(self, documents, batch_size=256):
        claimed = next(row for row in await list_source_files(kb_id=UUID(kb.id)) if row.document_id == changed_id)
        async with get_async_session() as session:
            advanced.extend(
                await advance_source_generations_in_session(
                    session,
                    kb_id=UUID(kb.id),
                    versions=[SourceVersion(document_id=changed_id, generation=claimed.generation)],
                )
            )
            await session.commit()
        return await original_embed(self, documents, batch_size)

    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", retry_during_embed)
    with pytest.raises(SourceGenerationConflict, match="before its index could be published"):
        await rebuild_provisional_kb(kb, file_sources=sources)
    assert await database.document_count() == 0
    rows = {row.document_id: row for row in await list_source_files(kb_id=UUID(kb.id))}
    assert rows[list(sources.values())[0].document_id].state == "failed"
    assert rows[changed_id].state == "queued"
    assert rows[changed_id].generation == advanced[0].generation
    assert len(pipeline.stored) == 2


@pytest.mark.parametrize("change", ["label", "bytes", "membership", "settings", "active"])
async def test_resume_rejects_a_different_snapshot_without_rewriting_published_evidence(
    source_kb, tmp_path, pipeline, change
):
    kb, database = source_kb
    await kb.save_to_database(is_active=False)
    sources = _stage(kb, tmp_path, [("Supplier.txt", b"Supplier evidence"), ("Risk.txt", b"Risk evidence")])
    await rebuild_provisional_kb(kb, file_sources=sources)
    if change == "label":
        path = next(iter(sources))
        sources[path] = sources[path].model_copy(update={"original_filename": "Changed.txt"})
    elif change == "bytes":
        path = next(iter(sources))
        sources[path] = sources[path].model_copy(update={"checksum_sha256": "b" * 64})
    elif change == "membership":
        sources.pop(next(iter(sources)))
    elif change == "settings":
        kb.chunk_size = 256
    else:
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE knowledge_bases SET is_active=true WHERE id=:id"), {"id": UUID(kb.id)}
            )
            await session.commit()
    before = await _snapshot(kb.id)
    rows = await list_source_files(kb_id=UUID(kb.id))
    with pytest.raises(SourceGenerationConflict):
        await rebuild_provisional_kb(kb, file_sources=sources)
    assert await _snapshot(kb.id) == before
    assert await list_source_files(kb_id=UUID(kb.id)) == rows
    assert await database.document_count() == 2
    assert len(pipeline.uploads) == 2
    assert len(pipeline.embeddings) == 1


@pytest.mark.parametrize("source_count", [1, 128])
async def test_initial_admission_and_resume_keep_round_trips_bounded(source_kb, tmp_path, source_count):
    kb, _database = source_kb
    await kb.save_to_database(is_active=False)
    sources = _stage(kb, tmp_path, [(f"Source {index}.txt", b"Evidence") for index in range(source_count)])
    db = await get_database()
    statements = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        fingerprint = build_kb_cache_fingerprint(kb)
        admitted = await admit_initial_source_files(
            kb_id=UUID(kb.id),
            sources=list(sources.values()),
            processing_fingerprint=fingerprint,
        )
        assert len(statements) == 6
        statements.clear()
        resumed = await admit_initial_source_files(
            kb_id=UUID(kb.id),
            sources=list(reversed(sources.values())),
            processing_fingerprint=fingerprint,
        )
        assert len(statements) == 3
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert resumed == list(reversed(admitted))
