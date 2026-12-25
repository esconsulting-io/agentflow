"""A source's chunk ids and indexes are the same whichever path writes it, and adding a file leaves others alone.

PostgreSQL, extraction, chunking, source custody and the batch worker are real. Only object storage and the
embedding provider are deterministic boundaries.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
import uuid
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.batch.job_store import get_status
from agentflow_core.batch.processor import process_kb_ingest_job
from agentflow_core.batch.source_jobs import submit_uploaded_source_job
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.database.connection import get_async_session
from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.source_files import (
    SourceFileInput,
    begin_source_processing,
    register_source_files_in_session,
)
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]

_FILES = {
    "policy": (
        b"# Supplier Policy\n\n"
        + b"Suppliers must report every incident to the procurement desk within twenty four hours. " * 6
        + b"\n\n## Audits\n\n"
        + b"Each supplier is audited once a year against the controls listed in the master agreement. " * 6
        + b"\n"
    ),
    "escalation": (
        b"# Escalation Guide\n\n"
        + b"Unresolved supplier incidents escalate to procurement leadership after two business days. " * 6
        + b"\n"
    ),
}


def _source(kb_id: str, document_id: str) -> SourceFileInput:
    content = _FILES[document_id]
    return SourceFileInput(
        document_id=document_id,
        object_key=f"knowledge_bases/{kb_id}/{document_id}.md",
        source_file=f"original/{document_id}.md",
        original_filename=f"{document_id}.md",
        media_type="text/markdown",
        size_bytes=len(content),
        checksum_sha256=hashlib.sha256(content).hexdigest(),
    )


@pytest.fixture
async def make_kb(processing_tenant, monkeypatch, tmp_path):
    """Persisted small-chunk KBs with object storage and the embedder stubbed; rows are removed afterwards."""
    created: list[KnowledgeBase] = []

    async def download(object_key):
        document_id = object_key.rsplit("/", 1)[1].removesuffix(".md")
        path = tmp_path / f"download-{uuid4()}-{document_id}.md"
        path.write_bytes(_FILES[document_id])
        return str(path)

    async def embed(_self, documents, batch_size=256):
        return [[0.1] * 1536 for _ in documents]

    monkeypatch.setattr(
        "agentflow_core.knowledge.knowledge_base.get_s3_service",
        lambda _tenant: SimpleNamespace(download_kb_file=download),
    )
    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)

    async def factory() -> KnowledgeBase:
        kb = make_knowledge_base(
            name=f"chunk-identity-{uuid4()}",
            description="Chunk identity",
            tenant=processing_tenant,
            chunk_size=200,
            overlap_percentage=0.0,
        )
        await kb.save_to_database()
        created.append(kb)
        return kb

    try:
        yield factory
    finally:
        async with get_async_session() as session:
            for kb in created:
                await session.execute(
                    sa.text("DELETE FROM batch_jobs WHERE metadata->'config'->>'kb_id' = :id"), {"id": kb.id}
                )
                await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id = :id"), {"id": UUID(kb.id)})
            await session.commit()


async def _full_build(kb: KnowledgeBase, tmp_path, document_ids: list[str]) -> None:
    """Index files through one full build, as KB creation does."""
    async with get_async_session() as session:
        versions = await register_source_files_in_session(
            session,
            kb_id=UUID(kb.id),
            sources=[_source(kb.id, document_id) for document_id in document_ids],
            state="queued",
        )
        await session.commit()
    records = await begin_source_processing(
        kb_id=UUID(kb.id), versions=versions, processing_fingerprint=build_kb_cache_fingerprint(kb)
    )
    managed_sources = {}
    for record in records:
        path = tmp_path / f"build-{kb.id}-{record.document_id}.md"
        path.write_bytes(_FILES[record.document_id])
        managed_sources[str(path)] = record
    assert await kb.build_or_load(force_rebuild=True, managed_sources=managed_sources) == set(document_ids)


async def _incremental_add(kb: KnowledgeBase, tenant: str, document_id: str) -> None:
    """Index one file through the add-files job (``process_file_incrementally``)."""
    submission = await submit_uploaded_source_job(
        sources=[_source(kb.id, document_id)],
        replacement=None,
        kb_id=UUID(kb.id),
        user_id=canonical_test_user_id("chunk-identity-owner"),
        tenant_id=tenant,
        budget_context=tenant_budget_context(tenant),
        denied_document_ids=(),
        denied_file_names=(),
    )
    await process_kb_ingest_job(submission.job_id, {"kb_id": kb.id}, tenant)
    assert (await get_status(submission.job_id))["status"] == "completed"


async def _chunks(kb: KnowledgeBase) -> dict[str, list[dict]]:
    """Each document's stored chunks in ``chunk_index`` order."""
    async with get_async_session() as session:
        rows = (
            await session.execute(
                sa.text(
                    "SELECT id, document_id, chunk_index, source_file, content, created_at, chunk_metadata "
                    "FROM kb_documents WHERE kb_id = :kb_id ORDER BY document_id, chunk_index"
                ),
                {"kb_id": kb.id},
            )
        ).mappings()
        chunks: dict[str, list[dict]] = {}
        for row in rows:
            chunks.setdefault(row["document_id"], []).append(dict(row))
    return chunks


def _expected_id(kb: KnowledgeBase, source_file: str, chunk_index: int) -> str:
    return f"{kb.id}:{uuid.uuid5(uuid.NAMESPACE_URL, f'{kb.id}/{source_file}').hex}:{chunk_index}"


def _assert_canonical_identity(kb: KnowledgeBase, chunks: list[dict]) -> None:
    assert [chunk["chunk_index"] for chunk in chunks] == list(range(len(chunks)))
    for chunk in chunks:
        assert chunk["id"] == _expected_id(kb, chunk["source_file"], chunk["chunk_index"])
        assert not {"kb_chunk_index", "total_kb_chunks", "document_uuid", "chunk_index"} & set(chunk["chunk_metadata"])


async def test_full_build_and_incremental_add_assign_the_same_chunk_identity(make_kb, processing_tenant, tmp_path):
    built = await make_kb()
    await _full_build(built, tmp_path, ["policy", "escalation"])
    added = await make_kb()
    await _full_build(added, tmp_path, ["escalation"])
    await _incremental_add(added, processing_tenant, "policy")

    built_policy = (await _chunks(built))["policy"]
    added_policy = (await _chunks(added))["policy"]

    assert len(built_policy) > 1
    _assert_canonical_identity(built, built_policy)
    _assert_canonical_identity(added, added_policy)
    assert [(c["chunk_index"], c["source_file"], c["content"]) for c in added_policy] == [
        (c["chunk_index"], c["source_file"], c["content"]) for c in built_policy
    ]


async def test_adding_a_file_leaves_existing_chunk_identity_unchanged(make_kb, processing_tenant, tmp_path):
    kb = await make_kb()
    await _full_build(kb, tmp_path, ["policy"])
    before = (await _chunks(kb))["policy"]

    await _incremental_add(kb, processing_tenant, "escalation")
    after = await _chunks(kb)

    assert after["policy"] == before
    _assert_canonical_identity(kb, after["escalation"])
    assert {chunk["id"] for chunk in after["escalation"]}.isdisjoint(chunk["id"] for chunk in before)
