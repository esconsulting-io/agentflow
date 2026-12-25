"""Initial creation retains exact originals and its batch job publishes fenced, per-file outcomes.

Real parsers, chunking, source custody, and vector writes own these assertions.
Deterministic storage/provider boundaries isolate lifecycle correctness from
the separate live quality and latency evaluation.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.app.asgi import app
from agentflow_core.app.endpoints import document_viewer
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.database.connection import (
    _tenant_database_registry,
    get_async_session,
    get_database,
    tenant_asyncpg_connection,
)
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.domain_errors import SourceGenerationConflict
from agentflow_core.knowledge import kb_registry
from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.source_files import (
    SourceFileInput,
    admit_initial_source_files_in_session,
    document_id_for_source_identity,
    read_source_file_page,
)
from agentflow_core.storage.s3_service import build_s3_key
from tests.fixtures.knowledge_base_rows import write_kb_row
from tests.fixtures.knowledge_bases import make_knowledge_base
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
            document_id=document_id_for_source_identity(object_key),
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

    from agentflow_core.document_parsing.image_text_policy import PdfRegionImageTextConfig

    monkeypatch.setattr(
        "agentflow_core.app.endpoints.knowledge_bases.create_from_files.default_file_image_text_config",
        AsyncMock(return_value=PdfRegionImageTextConfig(model="anthropic/claude-sonnet-4-6")),
    )
    stored = {}
    uploads = []
    embedding_calls = []
    downloads = []

    async def upload(*, kb_id, local_file_path, original_filename, expected_kb_created_at=None):
        object_key = build_s3_key("knowledge_bases", kb_id, Path(local_file_path).name)
        stored[object_key] = Path(local_file_path).read_bytes()
        uploads.append((object_key, original_filename))
        return object_key

    async def embed(_self, documents, batch_size=256):
        embedding_calls.append(list(documents))
        return [[0.1] * 1536 for _ in documents]

    async def upload_bytes(content, file_type, *parts, metadata=None, content_type=None, expected_kb_created_at=None):
        object_key = build_s3_key(file_type, *parts)
        stored[object_key] = content
        return object_key

    async def upload_bytes_if_absent(content, object_key, *, content_type, expected_kb_created_at=None):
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

    async def download_kb_file(object_key):
        path = Path(tempfile.mkdtemp(prefix="kb-download-")) / Path(object_key).name
        path.write_bytes(stored[object_key])
        downloads.append(path)
        return str(path)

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
        purge_kb_files=delete_kb_files,
        download_kb_file=download_kb_file,
    )
    monkeypatch.setattr("agentflow_core.storage.s3_service.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr("agentflow_core.batch.refresh.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr("agentflow_core.batch.kb_purge.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr("agentflow_core.knowledge.knowledge_base.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.knowledge_bases.create_from_files.get_s3_service", lambda _tenant: storage
    )
    monkeypatch.setattr("agentflow_core.knowledge.source_text.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr("agentflow_core.knowledge.sources.image_text_cache.get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    return SimpleNamespace(
        stored=stored, uploads=uploads, embeddings=embedding_calls, downloads=downloads, storage=storage
    )


async def _snapshot(kb_id):
    async with get_async_session() as session:
        row = (
            (
                await session.execute(
                    sa.text(
                        "SELECT (published_at IS NOT NULL AND archived_at IS NULL) AS is_active, "
                        "config, description FROM knowledge_bases WHERE id=:id"
                    ),
                    {"id": UUID(kb_id)},
                )
            )
            .mappings()
            .one()
        )
    return dict(row)


async def run_creation_job(job_id: str) -> None:
    """Run a queued creation job the way the batch worker dispatches it, from its own metadata."""
    from agentflow_core.batch.job_store import get_status
    from agentflow_core.batch.processor import process_kb_index_job, process_kb_ingest_job

    job = await get_status(job_id)
    assert job is not None
    metadata = job["metadata"]
    payload = dict(metadata["config"])
    if metadata["operation"] == "kb_ingest":
        await process_kb_ingest_job(job_id, payload, os.environ["TENANT"])
    else:
        await process_kb_index_job(
            job_id=job_id, request_payload=payload, tenant_id=os.environ["TENANT"], operation=metadata["operation"]
        )


async def create_from_staged(kb, sources, storage, tenant: str) -> str:
    """Store staged originals, then insert ``kb`` with its creation job and run it; returns the job id."""
    from agentflow_core.budget.providers import tenant_budget_context
    from agentflow_core.knowledge_bases.creation_runtime import insert_file_creation_row, submit_file_creation_job
    from tests.fixtures.principals import canonical_test_user_id

    await insert_file_creation_row(kb=kb, creation_scope=None)
    for path, source in sources.items():
        assert (
            await storage.upload_kb_file(kb_id=kb.id, local_file_path=path, original_filename=source.original_filename)
            == source.object_key
        )
    submission = await submit_file_creation_job(
        kb=kb,
        sources=list(sources.values()),
        user_id=canonical_test_user_id("source-creation-owner"),
        tenant_id=tenant,
        budget_context=tenant_budget_context(tenant),
    )
    await kb.initialize()
    await run_creation_job(submission.job_id)
    return submission.job_id


@pytest.mark.parametrize("upload", ["text", "pdf-with-vision", "pdf-without-vision"])
async def test_standard_upload_creation_retains_every_original_for_management_preview_and_download(
    app_dependency_overrides, processing_tenant, pipeline, tmp_path, monkeypatch, upload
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
    if upload == "pdf-with-vision":
        inputs.append(("Unreadable tables.pdf", b"not a PDF", "application/pdf"))
    elif upload == "pdf-without-vision":
        from io import BytesIO

        from PIL import Image

        from tests.fixtures.pdf_documents import Page, Picture, Text, build_pdf

        # A mixed page retains searchable text and discloses the skipped image.
        image = BytesIO()
        Image.new("RGB", (100, 100), "blue").save(image, format="PNG")
        pdf = build_pdf(
            [
                Page(
                    items=[
                        Text((40, 80), "Procurement records must identify the supplier risk owner."),
                        Picture((40, 120, 140, 220), image.getvalue()),
                    ]
                )
            ]
        )
        inputs[1] = ("Supplier risk.pdf", pdf, "application/pdf")
        monkeypatch.setattr(
            "agentflow_core.app.endpoints.knowledge_bases.create_from_files.default_file_image_text_config",
            AsyncMock(return_value=None),
        )
    else:
        from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError

        monkeypatch.setattr(
            "agentflow_core.app.endpoints.knowledge_bases.create_from_files.default_file_image_text_config",
            AsyncMock(side_effect=TenantModelPolicyError("No vision models available")),
        )
    app_dependency_overrides[get_current_user] = user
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
            assert response.status_code == 202, response.text
            payload = response.json()
            kb_id = payload["knowledge_base_id"]
            assert (await _snapshot(kb_id))["is_active"] is False
            await run_creation_job(payload["job_id"])
            detail = await client.get(f"/api/v1/knowledge-bases/{kb_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["processing_stats"]["pdf_images_skipped"] is (upload == "pdf-without-vision")
            sources = await client.get(f"/api/v1/knowledge-bases/{kb_id}/sources")
            assert sources.status_code == 200, sources.text
            inventory = sources.json()
            assert inventory["kb_id"] == kb_id
            assert (inventory["total_count"], inventory["processing_count"], inventory["has_more"]) == (
                len(inputs),
                0,
                False,
            )
            rows = (await read_source_file_page(kb_id=UUID(kb_id))).sources
            assert sorted(row.state for row in rows) == sorted(
                ["empty", "indexed", "indexed"] + (["failed"] if upload == "pdf-with-vision" else [])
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
            if upload == "pdf-with-vision":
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
        if kb_id is not None:
            registered = kb_registry.unregister(kb_id, "Managed standard upload")
            if registered is not None:
                await registered.close()
            async with get_async_session() as session:
                await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id=:id"), {"id": UUID(kb_id)})
                await session.commit()


async def test_mixed_creation_retains_every_original_and_batches_content_and_optional_vectors(
    processing_tenant, tmp_path, pipeline
):
    """Duplicate display names and malformed/empty files survive a successful mixed creation job."""
    kb = make_knowledge_base(
        name=f"mixed-creation-{uuid4()}",
        description="Mixed creation",
        tenant=processing_tenant,
        kb_metadata={"description": "Procurement"},
        multi_vector_fields=["description"],
    )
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
    job_id = await create_from_staged(kb, sources, pipeline.storage, processing_tenant)
    expected = list(sources.values())
    rows = {row.document_id: row for row in (await read_source_file_page(kb_id=UUID(kb.id))).sources}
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
    assert snapshot["is_active"] is True
    async with get_async_session() as session:
        await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=:id"), {"id": job_id})
        await session.commit()
    assert snapshot["config"]["source_paths"] == []
    assert snapshot["config"]["chunkless_source_paths"] == []
    async with tenant_asyncpg_connection() as conn:
        chunks = await conn.fetch(
            "SELECT document_id, source_file, s3_key, file_hash, chunk_metadata, "
            "description_embedding IS NOT NULL AS optional_vector FROM kb_documents WHERE kb_id=$1 "
            "ORDER BY document_id",
            kb.id,
        )
    assert len(chunks) == 2
    for chunk in chunks:
        original = next(source for source in expected if source.document_id == chunk["document_id"])
        metadata = chunk["chunk_metadata"]
        assert chunk["source_file"] == original.source_file == chunk["s3_key"]
        assert chunk["file_hash"] == original.checksum_sha256
        assert chunk["optional_vector"] is True
        assert metadata["file_name"] == metadata["original_filename"] == original.original_filename
        assert metadata["kb_cache_fingerprint"] == rows[original.document_id].processing_fingerprint


@pytest.mark.parametrize("source_count", [1, 128])
async def test_initial_admission_keeps_round_trips_bounded_and_admits_once(source_kb, tmp_path, source_count):
    kb, _database = source_kb
    await write_kb_row(kb, published=False)
    sources = _stage(kb, tmp_path, [(f"Source {index}.txt", b"Evidence") for index in range(source_count)])
    fingerprint = build_kb_cache_fingerprint(kb)
    db = await get_database()
    statements = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        async with get_async_session() as session:
            admitted = await admit_initial_source_files_in_session(
                session, kb_id=UUID(kb.id), sources=list(sources.values()), processing_fingerprint=fingerprint
            )
            await session.commit()
        # The exact-key pending-cleanup fence adds one constant query for either batch size.
        assert len(statements) == 6
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert [version.document_id for version in admitted] == [source.document_id for source in sources.values()]
    async with get_async_session() as session:
        with pytest.raises(SourceGenerationConflict, match="already admitted"):
            await admit_initial_source_files_in_session(
                session, kb_id=UUID(kb.id), sources=list(sources.values()), processing_fingerprint=fingerprint
            )
