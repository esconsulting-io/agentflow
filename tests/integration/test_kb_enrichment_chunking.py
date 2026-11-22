"""Uploaded files are chunked with exact page provenance, and configured enrichment is all-or-nothing per file.

Runs the real ``kb_ingest`` worker against PostgreSQL. Only the object store download, the embedding
provider, and the LLM calls are stubbed.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from reportlab.pdfgen import canvas
import sqlalchemy as sa

from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.batch.job_store import JobMetadata, create_job_in_session, get_results, get_status
from framework.batch.processor import process_kb_ingest_job
from framework.budget.providers import tenant_budget_context
from framework.database.connection import get_async_session
from framework.knowledge import kb_registry
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.processors.contextual_processor import ContextualChunkProcessor
from framework.knowledge.source_files import (
    SourceFileInput,
    SourceIngestItem,
    read_source_file_page,
    register_source_files_in_session,
)
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]

_PAGES = 3


def _pdf_bytes(path: Path) -> bytes:
    """A three-page PDF whose words name their page, so each chunk's true page is readable from its text."""
    document = canvas.Canvas(str(path), pagesize=(612, 792))
    for page in range(1, _PAGES + 1):
        for line in range(30):
            words = " ".join(f"p{page}w{line * 8 + index}" for index in range(8))
            document.drawString(40, 760 - line * 24, words)
        document.showPage()
    document.save()
    return path.read_bytes()


def _source(kb_id: str, document_id: str, content: bytes, suffix: str, media_type: str) -> SourceFileInput:
    return SourceFileInput(
        document_id=document_id,
        object_key=f"knowledge_bases/{kb_id}/{document_id}{suffix}",
        source_file=f"original/{document_id}{suffix}",
        original_filename=f"{document_id}{suffix}",
        media_type=media_type,
        size_bytes=len(content),
        checksum_sha256=hashlib.sha256(content).hexdigest(),
    )


@pytest.fixture
async def make_kb(processing_tenant, monkeypatch):
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={DEFAULT_EMBEDDING_MODEL}))
    created: list[KnowledgeBase] = []

    async def make(**settings) -> KnowledgeBase:
        kb = KnowledgeBase(
            name=f"enrichment-chunking-{uuid4()}", description="Chunking fixture", tenant=processing_tenant, **settings
        )
        await kb.save_to_database()
        await kb.vector_db._bootstrap()
        created.append(kb)
        return kb

    yield make
    async with get_async_session() as session:
        await session.execute(
            sa.text("DELETE FROM knowledge_bases WHERE id = ANY(:ids)"), {"ids": [UUID(kb.id) for kb in created]}
        )
        await session.commit()
    for kb in created:
        await kb.vector_db.close()


async def _ingest(kb, processing_tenant, monkeypatch, tmp_path, files: dict[SourceFileInput, bytes]):
    """Run one real kb_ingest job over ``files``; returns the job id and the embedded texts."""
    embedded: list[str] = []

    async def download(object_key):
        source, content = next(
            (source, content) for source, content in files.items() if source.object_key == object_key
        )
        path = tmp_path / f"download-{uuid4()}{Path(source.source_file).suffix}"
        path.write_bytes(content)
        return str(path)

    async def embed(_self, documents, batch_size=256):
        embedded.extend(documents)
        return [[0.1] * 1536 for _ in documents]

    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.get_s3_service", lambda _tenant: SimpleNamespace(download_kb_file=download)
    )
    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    job_id = f"enrichment-chunking-{uuid4()}"
    async with get_async_session() as session:
        versions = await register_source_files_in_session(
            session, kb_id=UUID(kb.id), sources=list(files), state="queued"
        )
        await create_job_in_session(
            session,
            job_id=job_id,
            user_id=canonical_test_user_id("enrichment-chunking-owner"),
            items=[SourceIngestItem(source_version=version).model_dump(mode="json") for version in versions],
            metadata=JobMetadata(
                operation="kb_ingest",
                runtime_scope_snapshot=None,
                tenant_id=processing_tenant,
                config={"kb_id": kb.id},
                budget_context=tenant_budget_context(processing_tenant).model_dump(mode="json", by_alias=True),
            ),
        )
        await session.commit()
    kb_registry.clear()
    await process_kb_ingest_job(job_id, {"kb_id": kb.id}, processing_tenant)
    return job_id, embedded


async def _chunks(kb_id: str, document_id: str) -> list[dict]:
    async with get_async_session() as session:
        rows = await session.execute(
            sa.text(
                "SELECT content, chunk_metadata FROM kb_documents "
                "WHERE kb_id=:id AND document_id=:document_id ORDER BY chunk_index"
            ),
            {"id": UUID(kb_id), "document_id": document_id},
        )
        return [dict(row) for row in rows.mappings()]


async def _delete_jobs(job_ids: list[str]) -> None:
    async with get_async_session() as session:
        await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=ANY(:ids)"), {"ids": job_ids})
        await session.commit()


@pytest.mark.parametrize("strategy", ["markdown", "html", "code", "recursive"])
async def test_pdf_chunks_record_the_page_they_come_from(make_kb, processing_tenant, monkeypatch, tmp_path, strategy):
    """Every chunk's page_number is the page its text is on, for structure-aware strategies too."""
    kb = await make_kb(chunking_strategy=strategy, chunk_size=150)
    content = _pdf_bytes(tmp_path / "paged.pdf")
    source = _source(kb.id, "paged", content, ".pdf", "application/pdf")
    job_id, _ = await _ingest(kb, processing_tenant, monkeypatch, tmp_path, {source: content})
    try:
        assert (await get_status(job_id))["status"] == "completed"
        chunks = await _chunks(kb.id, source.document_id)
        assert len(chunks) > _PAGES
        for chunk in chunks:
            # The chunk's first page tag: a page marker or a word like ``p2w17``.
            first_page = int(re.search(r"(?:--- Page |\bp)(\d+)", chunk["content"]).group(1))
            assert chunk["chunk_metadata"]["page_number"] == first_page, chunk["content"][:60]
        assert {chunk["chunk_metadata"]["page_number"] for chunk in chunks} == set(range(1, _PAGES + 1))
    finally:
        await _delete_jobs([job_id])


async def test_invalid_json_fails_only_that_file_with_a_retryable_error(
    make_kb, processing_tenant, monkeypatch, tmp_path
):
    """The JSON strategy rejects a file that is not JSON instead of quietly splitting it as text."""
    kb = await make_kb()
    good = b'{"policy": {"name": "incident response", "owner": "security"}}'
    broken = b"incident response, not json"
    good_source = _source(kb.id, "good", good, ".json", "application/json")
    broken_source = _source(kb.id, "broken", broken, ".json", "application/json")
    job_id, _ = await _ingest(kb, processing_tenant, monkeypatch, tmp_path, {good_source: good, broken_source: broken})
    try:
        rows = {row.document_id: row for row in (await read_source_file_page(kb_id=UUID(kb.id))).sources}
        assert rows["good"].state == "indexed"
        assert rows["broken"].state == "failed"
        assert "is not valid JSON" in rows["broken"].error_message
        assert await _chunks(kb.id, "broken") == []
    finally:
        await _delete_jobs([job_id])


async def test_one_failed_chunk_context_fails_the_whole_file(make_kb, processing_tenant, monkeypatch, tmp_path):
    """Contextual retrieval is configured, so a file is indexed only with context on every chunk."""
    kb = await make_kb(chunk_context_model="openai/gpt-4o-mini", chunk_size=100)
    content = " ".join(f"Supplier incident evidence item {index} covers recovery." for index in range(120)).encode()
    source = _source(kb.id, "contextual", content, ".txt", "text/plain")
    calls = 0

    async def create_chat_completion(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("provider rejected the context request")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Supplier evidence."))])

    monkeypatch.setattr(
        ContextualChunkProcessor,
        "llm_service",
        property(lambda _self: SimpleNamespace(create_chat_completion=create_chat_completion)),
    )
    job_id, embedded = await _ingest(kb, processing_tenant, monkeypatch, tmp_path, {source: content})
    try:
        assert [row["status"] for row in await get_results(job_id, 0, 10)] == ["failed"]
        [row] = (await read_source_file_page(kb_id=UUID(kb.id))).sources
        assert row.state == "failed"
        assert "provider rejected the context request" in row.error_message
        assert embedded == []
        assert await _chunks(kb.id, source.document_id) == []
    finally:
        await _delete_jobs([job_id])


async def test_chunk_context_is_generated_from_the_extracted_document(
    make_kb, processing_tenant, monkeypatch, tmp_path
):
    """Fails when the context model sees anything but the file's extracted text (for example the chunks joined back
    together, which repeats every overlap region), or when the context is written into the chunk text instead of the
    chunk's ``context`` field."""
    kb = await make_kb(chunk_context_model="openai/gpt-4o-mini", chunk_size=100)
    text = " ".join(f"Clause {index} assigns supplier recovery duty {index}." for index in range(60))
    content = text.encode()
    source = _source(kb.id, "contextual-source", content, ".txt", "text/plain")
    documents_seen: list[str] = []

    async def create_chat_completion(messages, **_kwargs):
        prompt = messages[0]["content"]
        documents_seen.append(prompt.split("<document>\n", 1)[1].split("\n</document>", 1)[0])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Supplier duty clause."))])

    monkeypatch.setattr(
        ContextualChunkProcessor,
        "llm_service",
        property(lambda _self: SimpleNamespace(create_chat_completion=create_chat_completion)),
    )
    job_id, _ = await _ingest(kb, processing_tenant, monkeypatch, tmp_path, {source: content})
    try:
        chunks = await _chunks(kb.id, source.document_id)
        assert len(chunks) > 1
        assert documents_seen == [text] * len(chunks)
        assert {chunk["chunk_metadata"]["context"] for chunk in chunks} == {"Supplier duty clause."}
        assert all(chunk["content"] in text for chunk in chunks)
    finally:
        await _delete_jobs([job_id])


async def test_stored_config_with_retired_contextual_mode_still_loads(make_kb):
    """Fails when a KB row saved with the retired ``contextual_mode`` key no longer loads, loads without the
    ``context`` field vector, or gets a different indexing fingerprint (which would mark its index stale)."""
    kb = await make_kb(chunk_context_model="openai/gpt-4o-mini")
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE knowledge_bases SET config = config || CAST(:retired AS jsonb) WHERE id = :id"),
            {"retired": '{"contextual_mode": "field"}', "id": UUID(kb.id)},
        )
        await session.commit()

    loaded = await KnowledgeBase.load_from_database(kb.id, include_empty=True)

    assert loaded is not None
    assert loaded.multi_vector_fields == ["context"]
    assert build_kb_cache_fingerprint(loaded) == build_kb_cache_fingerprint(kb)


async def test_failed_metadata_enrichment_fails_that_file_and_indexes_the_rest(
    make_kb, processing_tenant, monkeypatch, tmp_path
):
    """A file whose configured enrichment failed is not indexed unenriched; its siblings keep their enrichment."""
    kb = await make_kb(enrichment_schema={"fields": [{"name": "topic", "type": "extraction", "prompt": "Main topic"}]})
    files = {
        _source(kb.id, "enriched", content := b"Supplier incident response plan.", ".txt", "text/plain"): content,
        _source(kb.id, "unenriched", content := b"Vendor onboarding checklist.", ".txt", "text/plain"): content,
    }

    async def execute_operation(config, tenant_id, max_concurrent=10, **_kwargs):
        results = []
        for item in config.items:
            if "Vendor" in item.payload["content"]:
                results.append({"id": item.id, "success": False, "result": None, "error": "model returned no JSON"})
            else:
                results.append(
                    {"id": item.id, "success": True, "result": {"topic": "incident response"}, "error": None}
                )
        return results

    monkeypatch.setattr("framework.knowledge.enrichment.processor.execute_operation", execute_operation)
    job_id, _ = await _ingest(kb, processing_tenant, monkeypatch, tmp_path, files)
    try:
        rows = {row.document_id: row for row in (await read_source_file_page(kb_id=UUID(kb.id))).sources}
        assert rows["enriched"].state == "indexed"
        assert rows["unenriched"].state == "failed"
        assert rows["unenriched"].error_message == (
            "File processing failed: Metadata enrichment failed: model returned no JSON. Retry processing."
        )
        [chunk] = await _chunks(kb.id, "enriched")
        assert chunk["chunk_metadata"]["topic"] == "incident response"
        assert await _chunks(kb.id, "unenriched") == []
    finally:
        await _delete_jobs([job_id])
