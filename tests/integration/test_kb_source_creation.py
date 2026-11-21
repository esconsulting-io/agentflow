"""Initial creation retains exact originals and publishes fenced, per-file outcomes.

Real parsers, chunking, source custody, and vector writes own these assertions.
Deterministic storage/provider boundaries isolate lifecycle correctness from
the separate live quality and latency evaluation.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import threading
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
from framework.batch.job_store import get_status, mark_cancelled, mark_processing
from framework.budget.providers import tenant_budget_context
from framework.database.connection import _tenant_database_registry, get_async_session, get_database
from framework.database.migration_models import Agent
from framework.database.tenant_provisioning import TenantProvisioner
from framework.knowledge import creation, creation_ownership as ownership_module, kb_registry
from framework.knowledge.creation_ownership import (
    CreationConflictError,
    CreationWorkerOwnership,
    claim_generated_resources,
    run_with_generated_resource_heartbeat,
)
from framework.knowledge.creation_runtime import rebuild_provisional_kb
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint
from framework.knowledge.knowledge_base import KnowledgeBase, _document_id_for_source_identity
from framework.knowledge.source_files import (
    SourceFileInput,
    SourceGenerationConflict,
    SourceProcessingFailure,
    SourceVersion,
    admit_initial_source_files,
    advance_source_generations_in_session,
    begin_source_processing,
    fail_source_processing,
    list_source_files,
)
from framework.services.s3_service import S3Service, build_s3_key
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
async def test_initial_admission_and_resume_keep_round_trips_bounded(claimed_creation, tmp_path, source_count):
    kb, ownership = claimed_creation.kb, claimed_creation.ownership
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
            creation_ownership=ownership,
        )
        assert len(statements) == 7
        statements.clear()
        resumed = await admit_initial_source_files(
            kb_id=UUID(kb.id),
            sources=list(reversed(sources.values())),
            processing_fingerprint=fingerprint,
            creation_ownership=ownership,
        )
        assert len(statements) == 4
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert resumed == list(reversed(admitted))


@pytest.fixture
async def creation_job(processing_tenant, processing_tool_catalog, pipeline, monkeypatch):
    """Own a complete creation operation, sources, job, agent, and cleanup."""
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    operation_id = uuid4()
    name = f"Managed supplier corpus {operation_id}"
    settings = {
        "name": name,
        "description": "Supplier recovery and risk evidence",
        "source_type": "file",
        "tags_list": [],
        "group": "Knowledge Bases",
        "icon": None,
        "icon_color": None,
        "animation_type": None,
        "chunk_size": 1000,
        "overlap_percentage": 0.1,
        "chunking_strategy": "recursive",
        "vector_db_type": "pgvector",
        "kb_meta": None,
        "chunk_context_model": None,
        "enrichment_schema": None,
        "multi_vector_fields": None,
        "reranker_model": None,
        "default_title_alpha": None,
        "default_field_alphas_map": None,
        "created_by_user_id": "source-creation-owner",
        "enable_llm_enrichment": False,
    }
    payloads = [
        ("_Supplier résumé [final].txt", b"Supplier incident recovery evidence"),
        ("_Empty résumé.txt", b"  \n"),
        ("Tables.pdf", b"not a PDF"),
    ]
    manifests = []
    for index, (filename, content) in enumerate(payloads):
        object_key = f"temp/kb_creation_operations/{operation_id}/sources/{index:04d}_{filename}"
        pipeline.stored[object_key] = content
        manifests.append(
            creation.ManifestInput(
                source_type="file",
                source_definition={"filename": filename, "storage": "s3"},
                object_key=object_key,
                checksum_sha256=hashlib.sha256(content).hexdigest(),
                size_bytes=len(content),
                media_type="application/pdf" if filename.endswith(".pdf") else "text/plain",
            )
        )
    agent_id = f"source-creation-main-{operation_id}"
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name="MainAgent", is_system_agent=True))
        await session.commit()
    accepted = await creation.submit_operation(
        tenant_id=processing_tenant,
        actor_id="source-creation-owner",
        idempotency_key=f"source-creation-{operation_id}",
        name=name,
        source_type="file",
        settings=settings,
        manifests=manifests,
        runtime_context={"budget_context": tenant_budget_context(processing_tenant).model_dump(mode="json")},
        operation_id=operation_id,
    )
    assert accepted["status"] == "queued"
    operation, _retained_inputs = await creation.operation_execution_context(str(operation_id), processing_tenant)
    kb_id = str(operation.target_kb_id)
    job_id = creation._job_id(operation_id, 1)
    try:
        yield SimpleNamespace(
            operation_id=operation_id,
            kb_id=kb_id,
            job_id=job_id,
            tenant=processing_tenant,
            agent_id=agent_id,
            name=name,
            settings=settings,
            payloads=payloads,
        )
    finally:
        registered = kb_registry.unregister(kb_id, name)
        if registered is not None:
            await registered.close()
        async with get_async_session() as session:
            for statement, params in [
                ("DELETE FROM knowledge_bases WHERE id=:id", {"id": UUID(kb_id)}),
                ("DELETE FROM kb_creation_operations WHERE id=:id", {"id": operation_id}),
                ("DELETE FROM batch_jobs WHERE metadata->'config'->>'operation_id'=:id", {"id": str(operation_id)}),
                ("DELETE FROM agents WHERE id=:id", {"id": agent_id}),
            ]:
                await session.execute(sa.text(statement), params)
            await session.commit()


async def test_durable_worker_publishes_custody_and_releases_only_staging_copies(creation_job, pipeline):
    """Real operation/job/ledger publication retains good, empty, and failed originals."""
    job = creation_job
    operation_id, kb_id, job_id = job.operation_id, job.kb_id, job.job_id
    processing_tenant, agent_id, payloads = job.tenant, job.agent_id, job.payloads
    await creation.process_kb_creation_job(job_id=job_id, operation_id=str(operation_id), tenant_id=processing_tenant)
    completed = await creation.get_operation(str(operation_id), processing_tenant)
    assert completed["status"] == "ready"
    assert (await get_status(job_id))["status"] == "completed"
    rows = await list_source_files(kb_id=UUID(kb_id))
    by_name = {row.original_filename: row for row in rows}
    assert set(by_name) == {filename for filename, _content in payloads}
    assert [by_name[filename].state for filename, _content in payloads] == ["indexed", "empty", "failed"]
    assert (await _snapshot(kb_id))["is_active"] is True
    assert (await _snapshot(kb_id))["config"]["source_config"]["processing_status"] == "ready"
    assert (await _snapshot(kb_id))["config"]["source_paths"] == []
    assert len(pipeline.embeddings) == 1
    assert len(pipeline.uploads) == 3
    assert set(pipeline.stored) == {row.object_key for row in rows}
    for filename, content in payloads:
        assert pipeline.stored[by_name[filename].object_key] == content
    assert all(not path.parent.exists() for path in pipeline.downloads)
    async with get_async_session() as session:
        assignment = await session.scalar(
            sa.text("SELECT is_active FROM agent_knowledge_bases WHERE agent_id=:agent AND knowledge_base_id=:id"),
            {"agent": agent_id, "id": UUID(kb_id)},
        )
        inputs = list(
            await session.scalars(
                sa.text("SELECT status FROM kb_creation_resource_ledger WHERE operation_id=:id AND ownership='input'"),
                {"id": operation_id},
            )
        )
    assert assignment is True
    assert inputs == ["absent"] * 3
    await creation.process_kb_creation_job(job_id=job_id, operation_id=str(operation_id), tenant_id=processing_tenant)
    assert len(pipeline.embeddings) == 1
    assert len(pipeline.uploads) == 3


@pytest.fixture
async def claimed_creation(creation_job):
    job = creation_job
    claim = await mark_processing(job.job_id)
    assert claim is not None
    leased, _settings = await creation.lease_operation(str(job.operation_id), job.tenant, "creation-seam-lease")
    ownership = CreationWorkerOwnership(
        operation_id=job.operation_id,
        attempt_id=UUID(leased["attempt"]["id"]),
        tenant_id=job.tenant,
        lease_token="creation-seam-lease",
        job=claim,
    )
    settings = dict(job.settings)
    settings.pop("enable_llm_enrichment")
    from framework.knowledge.creation_runtime import create_kb_instance

    kb = create_kb_instance(**settings, source_paths=[], tenant=job.tenant, kb_id=job.kb_id)
    await kb.save_to_database(is_active=False, creation_ownership=ownership)
    try:
        yield SimpleNamespace(job=job, kb=kb, ownership=ownership)
    finally:
        await kb.close()


@pytest.mark.parametrize(
    ("boundary", "loss"),
    [(boundary, "replaced") for boundary in ["save", "admission", "processing", "failure"]]
    + [
        ("publication", loss)
        for loss in ["replaced", "expired", "cancelled", "job_replaced", "job_cancelled", "wrong_tenant"]
    ],
)
async def test_lost_creation_ownership_cannot_mutate_provisional_custody(
    claimed_creation, tmp_path, pipeline, boundary, loss
):
    """Lost ownership rejects each durable seam before changing a row or index."""
    kb, ownership = claimed_creation.kb, claimed_creation.ownership
    sources = _stage(kb, tmp_path, [("Supplier.txt", b"Supplier recovery evidence")])
    fingerprint = build_kb_cache_fingerprint(kb)
    versions = []
    records = []
    if boundary in {"processing", "publication", "failure"}:
        versions = await admit_initial_source_files(
            kb_id=UUID(kb.id),
            sources=list(sources.values()),
            processing_fingerprint=fingerprint,
            creation_ownership=ownership,
        )
    if boundary in {"publication", "failure"}:
        records = await begin_source_processing(
            kb_id=UUID(kb.id),
            versions=versions,
            processing_fingerprint=fingerprint,
            creation_ownership=ownership,
        )
    before = await list_source_files(kb_id=UUID(kb.id))
    async with get_async_session() as session:
        if loss == "replaced":
            statement = "UPDATE kb_creation_attempts SET lease_token='replacement-owner' WHERE id=:id"
            params = {"id": ownership.attempt_id}
        elif loss == "expired":
            statement = "UPDATE kb_creation_attempts SET lease_expires_at=:expired WHERE id=:id"
            params = {"id": ownership.attempt_id, "expired": creation._now() - timedelta(seconds=1)}
        elif loss == "cancelled":
            statement = "UPDATE kb_creation_attempts SET cancel_requested_at=CURRENT_TIMESTAMP WHERE id=:id"
            params = {"id": ownership.attempt_id}
        elif loss == "job_replaced":
            statement = (
                "UPDATE batch_jobs SET claim_token=:replacement, claim_generation=claim_generation+1 WHERE id=:id"
            )
            params = {"id": ownership.job.job_id, "replacement": uuid4()}
        elif loss == "job_cancelled":
            statement = None
        else:
            statement = None
            ownership = replace(ownership, tenant_id="a-different-tenant")
        if statement is not None:
            await session.execute(sa.text(statement), params)
        if boundary == "save":
            await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id=:id"), {"id": UUID(kb.id)})
        await session.commit()
    if loss == "job_cancelled":
        assert await mark_cancelled(ownership.job.job_id, "Owned creation cancellation") is True
    if loss == "expired":
        with pytest.raises(CreationConflictError, match="lease was replaced"):
            await creation.renew_operation_lease(
                str(ownership.operation_id), ownership.tenant_id, ownership.lease_token
            )
    with pytest.raises(CreationConflictError, match="no longer owns"):
        if boundary == "save":
            await kb.save_to_database(is_active=False, creation_ownership=ownership)
        elif boundary == "admission":
            await admit_initial_source_files(
                kb_id=UUID(kb.id),
                sources=list(sources.values()),
                processing_fingerprint=fingerprint,
                creation_ownership=ownership,
            )
        elif boundary == "processing":
            await begin_source_processing(
                kb_id=UUID(kb.id),
                versions=versions,
                processing_fingerprint=fingerprint,
                creation_ownership=ownership,
            )
        elif boundary == "publication":
            await kb.build_or_load(
                force_rebuild=True,
                managed_sources={next(iter(sources)): records[0]},
                creation_ownership=ownership,
            )
        else:
            await fail_source_processing(
                kb_id=UUID(kb.id),
                failures=[SourceProcessingFailure(**versions[0].model_dump(), error_message="A stale failure")],
                creation_ownership=ownership,
            )
    assert await list_source_files(kb_id=UUID(kb.id)) == before
    async with get_async_session() as session:
        chunks = await session.scalar(sa.text("SELECT count(*) FROM kb_documents WHERE kb_id=:id"), {"id": UUID(kb.id)})
        exists = await session.scalar(sa.text("SELECT count(*) FROM knowledge_bases WHERE id=:id"), {"id": UUID(kb.id)})
    assert chunks == 0
    assert exists == (0 if boundary == "save" else 1)


async def test_ready_creation_rejects_stale_save_and_cleanup(claimed_creation, tmp_path, pipeline):
    """A late creator cannot hide or delete the KB that won publication."""
    job, kb, ownership = claimed_creation.job, claimed_creation.kb, claimed_creation.ownership
    sources = _stage(kb, tmp_path, [("Supplier.txt", b"Supplier recovery evidence")])
    await rebuild_provisional_kb(kb, file_sources=sources, creation_ownership=ownership)
    for stage in ["validating", "publishing"]:
        await creation.advance_worker_stage(str(job.operation_id), job.tenant, ownership.lease_token, stage)
    ready = await creation.publish_operation(
        str(job.operation_id), job.tenant, ownership.lease_token, ownership=ownership
    )
    before = await _snapshot(kb.id)
    original_rows = await list_source_files(kb_id=UUID(kb.id))
    original_storage = dict(pipeline.stored)
    kb.description = "A stale description"
    with pytest.raises(CreationConflictError, match="no longer owns"):
        await kb.save_to_database(is_active=False, creation_ownership=ownership)
    assert (
        await creation.compensate_operation(
            str(job.operation_id), job.tenant, expected_lease_token=ownership.lease_token
        )
        == ready
    )
    assert await _snapshot(kb.id) == before
    assert await list_source_files(kb_id=UUID(kb.id)) == original_rows
    assert pipeline.stored == original_storage
    assert before["is_active"] is True
    assert original_rows[0].chunk_count == 1


@pytest.fixture
def generated_resource_clock(monkeypatch):
    """Own lease time independently of runner scheduling and PostgreSQL round trips."""

    class Clock:
        value = creation._now()

        @classmethod
        def now(cls, _timezone=None):
            # Keep distinct state-transition timestamps without tying lease
            # expiry to actual scheduler/DB latency.
            cls.value += timedelta(microseconds=1)
            return cls.value

    monkeypatch.setattr(ownership_module, "datetime", Clock)
    monkeypatch.setattr(creation, "_now", Clock.now)
    monkeypatch.setattr(ownership_module, "KB_CREATION_STALE_SECONDS", 0.6)
    return Clock


@pytest.mark.parametrize("writer", ["file", "bytes"])
async def test_recovery_and_cleanup_defer_until_cancelled_storage_executor_settles(
    claimed_creation, pipeline, tmp_path, monkeypatch, writer, generated_resource_clock
):
    """Independent recovery cannot delete a prefix while a cancelled SDK thread can still write."""
    job, kb, ownership = claimed_creation.job, claimed_creation.kb, claimed_creation.ownership
    source = tmp_path / "source.txt"
    source.write_bytes(b"Retained supplier evidence")
    started, release = threading.Event(), threading.Event()
    cancellation_observed = asyncio.Event()

    class StorageClient:
        def upload_fileobj(self, file, _bucket, key, **_kwargs):
            started.set()
            assert release.wait(timeout=5)
            pipeline.stored[key] = file.read()

    service = S3Service(job.tenant)
    service.s3_client = StorageClient()
    original_settle = service._settle_storage_write

    async def settle(completion):
        cancellation_observed.set()
        await original_settle(completion)

    monkeypatch.setattr(service, "_settle_storage_write", settle)
    lease = await claim_generated_resources(ownership, kb_id=UUID(kb.id))
    async with get_async_session() as session:
        first_deadline = await session.scalar(
            sa.text(
                "SELECT upload_lease_expires_at FROM kb_creation_resource_ledger "
                "WHERE operation_id=:id AND resource_type='storage_prefix'"
            ),
            {"id": job.operation_id},
        )
    transfer = asyncio.create_task(
        run_with_generated_resource_heartbeat(
            service.upload_kb_file(kb.id, str(source))
            if writer == "file"
            else service.upload_bytes(source.read_bytes(), "knowledge_bases", kb.id, "source.txt"),
            lease,
        )
    )
    try:
        assert await asyncio.to_thread(started.wait, 5)
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE kb_creation_attempts SET lease_expires_at=:expired WHERE id=:id"),
                {"expired": creation._now() - timedelta(seconds=1), "id": ownership.attempt_id},
            )
            await session.commit()
        await creation.recover_creation_operations(job.tenant)
        current = await creation.get_operation(str(job.operation_id), job.tenant)
        assert current["status"] == "processing"
        assert current["attempt"]["id"] == str(ownership.attempt_id)
        await creation.cancel_operation(
            str(job.operation_id), job.tenant, "source-creation-owner", current["version"], "cancel-source-seam"
        )
        await creation.fail_operation(
            str(job.operation_id), job.tenant, category="cancelled", diagnostic_ref="source-seam"
        )
        transfer.cancel()
        await asyncio.wait_for(cancellation_observed.wait(), timeout=3)
        # A real renewal must move the persisted deadline after cancellation.
        # Wall-clock scheduling may take longer than this artificial 0.6s lease;
        # only this explicit clock advance owns expiry in the test.
        generated_resource_clock.value += timedelta(seconds=0.2)
        renewal_after = generated_resource_clock.value
        # Observe an actual renewal after cancellation, using the persisted
        # deadline rather than assuming the SDK drain finished on a timer.
        async with asyncio.timeout(3):
            while True:
                async with get_async_session() as session:
                    renewed_token, renewed_deadline = (
                        await session.execute(
                            sa.text(
                                "SELECT upload_lease_token, upload_lease_expires_at FROM kb_creation_resource_ledger "
                                "WHERE operation_id=:id AND resource_type='storage_prefix'"
                            ),
                            {"id": job.operation_id},
                        )
                    ).one()
                if renewed_deadline >= renewal_after + timedelta(seconds=0.6):
                    break
                await asyncio.sleep(0.01)
        assert renewed_token == lease.token
        assert renewed_deadline > first_deadline
        deferred = await creation.compensate_operation(str(job.operation_id), job.tenant)
        assert deferred["status"] == "cleanup_pending"
        assert transfer.done() is False
        assert (await _snapshot(kb.id))["is_active"] is False
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await transfer
        assert pipeline.stored[f"knowledge_bases/{kb.id}/source.txt"] == source.read_bytes()
        cleaned = await creation.compensate_operation(str(job.operation_id), job.tenant)
        assert cleaned["status"] == "failed_clean"
        assert pipeline.stored == {}
        async with get_async_session() as session:
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM knowledge_bases WHERE id=:id"), {"id": UUID(kb.id)})
                == 0
            )
    finally:
        release.set()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await transfer


@pytest.mark.parametrize("loss", ["expired", "replaced"])
async def test_generated_resource_heartbeat_rejects_lost_lease(claimed_creation, generated_resource_clock, loss):
    """Controlled lease time must still reject expiry and a newer PostgreSQL owner."""
    job, kb, ownership = claimed_creation.job, claimed_creation.kb, claimed_creation.ownership
    lease = await claim_generated_resources(ownership, kb_id=UUID(kb.id))
    generated_resource_clock.value += timedelta(seconds=1)
    replacement = await claim_generated_resources(ownership, kb_id=UUID(kb.id)) if loss == "replaced" else None
    async with get_async_session() as session:
        expected_deadline = await session.scalar(
            sa.text(
                "SELECT upload_lease_expires_at FROM kb_creation_resource_ledger "
                "WHERE operation_id=:id AND resource_type='storage_prefix'"
            ),
            {"id": job.operation_id},
        )
    settled = asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        finally:
            settled.set()

    task = asyncio.create_task(run_with_generated_resource_heartbeat(work(), lease))
    try:
        done, _ = await asyncio.wait({task}, timeout=3)
        assert task in done, "heartbeat must reject the lost lease without caller cancellation"
        message = (
            "Generated-resource lease was lost"
            if loss == "expired"
            else "Generated-resource lease was replaced before release"
        )
        with pytest.raises(CreationConflictError, match=f"^{message}$"):
            await task
        assert settled.is_set()
        async with get_async_session() as session:
            token, deadline = (
                await session.execute(
                    sa.text(
                        "SELECT upload_lease_token, upload_lease_expires_at FROM kb_creation_resource_ledger "
                        "WHERE operation_id=:id AND resource_type='storage_prefix'"
                    ),
                    {"id": job.operation_id},
                )
            ).one()
        assert token == (replacement.token if replacement is not None else None)
        assert deadline == (expected_deadline if replacement is not None else None)
    finally:
        task.cancel()
        with contextlib.suppress(CreationConflictError, asyncio.CancelledError):
            await task


async def test_concurrent_cleanup_has_one_prefix_owner(claimed_creation, pipeline, monkeypatch):
    """A second cleanup cannot mark completion or delete again while the first is running."""
    job = claimed_creation.job
    await creation.fail_operation(
        str(job.operation_id), job.tenant, category="processing_failed", diagnostic_ref="cleanup-seam"
    )
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    original_delete = pipeline.storage.delete_kb_files

    async def delete(kb_id):
        calls.append(kb_id)
        started.set()
        await release.wait()
        return await original_delete(kb_id)

    monkeypatch.setattr(pipeline.storage, "delete_kb_files", delete)
    cleanup = asyncio.create_task(creation.compensate_operation(str(job.operation_id), job.tenant))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        assert (await creation.compensate_operation(str(job.operation_id), job.tenant))["status"] == "cleanup_pending"
        release.set()
        assert (await cleanup)["status"] == "failed_clean"
        assert calls == [job.kb_id]
        assert (await creation.compensate_operation(str(job.operation_id), job.tenant))["status"] == "failed_clean"
        assert calls == [job.kb_id]
    finally:
        release.set()
        await cleanup


@pytest.mark.parametrize("stale", [False, True])
async def test_recovery_requeues_only_abandoned_queued_creation(creation_job, stale):
    """A real queued operation gets one recovery job only after its queue expires."""
    job = creation_job
    before = await creation.get_operation(str(job.operation_id), job.tenant)
    if stale:
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE kb_creation_attempts SET updated_at=:expired WHERE operation_id=:id"),
                {
                    "expired": creation._now() - timedelta(seconds=creation.KB_CREATION_STALE_SECONDS + 1),
                    "id": job.operation_id,
                },
            )
            await session.commit()
    assert (await creation.recover_creation_operations(job.tenant))["recovered"] == int(stale)
    after = await creation.get_operation(str(job.operation_id), job.tenant)
    assert after["status"] == "queued"
    assert after["version"] == before["version"] + int(stale)
    async with get_async_session() as session:
        jobs = list(
            await session.scalars(
                sa.text("SELECT id FROM batch_jobs WHERE metadata->'config'->>'operation_id'=:id"),
                {"id": str(job.operation_id)},
            )
        )
    assert job.job_id in jobs
    assert len(jobs) == 1 + int(stale)
    assert (await creation.recover_creation_operations(job.tenant))["recovered"] == 0


async def test_restarted_worker_resumes_published_sources_without_reembedding(creation_job, pipeline, monkeypatch):
    """A crash before readiness preserves exact checkpoints for the recovered worker."""
    job = creation_job
    advance = creation.advance_worker_stage

    async def prepare_model(_self, _tenant):
        return "openai/text-embedding-3-large"

    monkeypatch.setattr(LiteLLMEmbedder, "prepare_model", prepare_model)

    async def crash_before_validation(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(creation, "advance_worker_stage", crash_before_validation)
    with pytest.raises(asyncio.CancelledError):
        await creation.process_kb_creation_job(
            job_id=job.job_id, operation_id=str(job.operation_id), tenant_id=job.tenant
        )
    before = await list_source_files(kb_id=UUID(job.kb_id))
    assert sorted(row.state for row in before) == ["empty", "failed", "indexed"]
    assert len(pipeline.embeddings) == 1
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE kb_creation_attempts SET lease_expires_at=:expired WHERE operation_id=:id"),
            {"expired": creation._now() - timedelta(seconds=1), "id": job.operation_id},
        )
        await session.commit()
    assert (await creation.recover_creation_operations(job.tenant))["recovered"] == 1
    async with get_async_session() as session:
        recovered_id = await session.scalar(
            sa.text(
                "SELECT id FROM batch_jobs WHERE metadata->>'operation'='kb_create' "
                "AND metadata->'config'->>'operation_id'=:id AND status='queued'"
            ),
            {"id": str(job.operation_id)},
        )
    monkeypatch.setattr(creation, "advance_worker_stage", advance)
    await creation.process_kb_creation_job(
        job_id=recovered_id, operation_id=str(job.operation_id), tenant_id=job.tenant
    )
    assert (await creation.get_operation(str(job.operation_id), job.tenant))["status"] == "ready"
    assert len(pipeline.embeddings) == 1
    assert len(pipeline.uploads) == 4  # Only the failed parser is retried.
    after = await list_source_files(kb_id=UUID(job.kb_id))
    assert [(row.document_id, row.generation, row.published_generation, row.state) for row in after] == [
        (row.document_id, row.generation, row.published_generation, row.state) for row in before
    ]
    assert (await get_status(recovered_id))["status"] == "completed"


async def test_creation_losing_its_batch_claim_cannot_activate_index(claimed_creation, tmp_path, pipeline):
    """Loss after vector publication still prevents catalog visibility and agent assignment."""
    job, kb, ownership = claimed_creation.job, claimed_creation.kb, claimed_creation.ownership
    sources = _stage(kb, tmp_path, [("Supplier.txt", b"Supplier recovery evidence")])
    await rebuild_provisional_kb(kb, file_sources=sources, creation_ownership=ownership)
    for stage in ["validating", "publishing"]:
        await creation.advance_worker_stage(str(job.operation_id), job.tenant, ownership.lease_token, stage)
    assert await mark_cancelled(job.job_id, "Owned creation cancellation") is True
    with pytest.raises(CreationConflictError, match="no longer owns"):
        await creation.publish_operation(str(job.operation_id), job.tenant, ownership.lease_token, ownership=ownership)
    assert (await _snapshot(kb.id))["is_active"] is False
    assert await KnowledgeBase.load_from_database(kb.id) is None
    async with get_async_session() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM agent_knowledge_bases WHERE knowledge_base_id=:id"), {"id": UUID(kb.id)}
            )
            == 0
        )
