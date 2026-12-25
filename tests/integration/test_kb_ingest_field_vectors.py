"""Files added or retried after creation get the same field vectors as files indexed by the full build.

PostgreSQL, extraction, chunking, contextual retrieval, source custody and the batch
worker are real. Only object storage, the embedding provider, and the context model's
completion are deterministic boundaries.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.batch.job_store import get_status
from agentflow_core.batch.processor import process_kb_ingest_job
from agentflow_core.batch.source_jobs import submit_failed_source_retry_job, submit_uploaded_source_job
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.database.connection import get_async_session
from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.processors.contextual_processor import ContextualChunkProcessor
from agentflow_core.knowledge.source_files import (
    SourceFileInput,
    SourceProcessingFailure,
    begin_source_processing,
    fail_source_processing,
    read_source_file_page,
    register_source_files_in_session,
)
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]

_CONTEXT = "Situates the passage within the supplier policy."
_FILES = {
    "initial": b"# Supplier Policy\n\nSuppliers must report incidents within 24 hours.\n",
    "added": b"# Escalation Guide\n\nUnresolved supplier incidents escalate to procurement leadership.\n",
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
async def field_vector_kb(processing_tenant, monkeypatch, tmp_path):
    """A KB with a title vector and the default chunk-context ``context`` vector, plus provider stubs."""
    kb = make_knowledge_base(
        name=f"field-vectors-{uuid4()}",
        description="Field vector parity",
        tenant=processing_tenant,
        multi_vector_fields=["title"],
        contextual_model="openai/gpt-5.4-mini",
    )
    await kb.save_to_database()
    embed_calls: list[list[str]] = []

    async def download(object_key):
        document_id = object_key.rsplit("/", 1)[1].removesuffix(".md")
        path = tmp_path / f"download-{document_id}.md"
        path.write_bytes(_FILES[document_id])
        return str(path)

    async def embed(_self, documents, batch_size=256):
        embed_calls.append(list(documents))
        return [[0.1] * 1536 for _ in documents]

    async def complete(**_kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=_CONTEXT))])

    monkeypatch.setattr(
        "agentflow_core.knowledge.knowledge_base.get_s3_service",
        lambda _tenant: SimpleNamespace(download_kb_file=download),
    )
    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    monkeypatch.setattr(
        ContextualChunkProcessor,
        "llm_service",
        property(lambda _self: SimpleNamespace(create_chat_completion=complete)),
    )
    try:
        yield kb, embed_calls, tmp_path
    finally:
        async with get_async_session() as session:
            await session.execute(
                sa.text("DELETE FROM batch_jobs WHERE metadata->'config'->>'kb_id' = :id"), {"id": kb.id}
            )
            await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id = :id"), {"id": UUID(kb.id)})
            await session.commit()


async def _build_initial_file(kb: KnowledgeBase, tmp_path) -> None:
    """Index the creation file through the full build, as KB creation does."""
    source = _source(kb.id, "initial")
    async with get_async_session() as session:
        versions = await register_source_files_in_session(session, kb_id=UUID(kb.id), sources=[source], state="queued")
        await session.commit()
    records = await begin_source_processing(
        kb_id=UUID(kb.id), versions=versions, processing_fingerprint=build_kb_cache_fingerprint(kb)
    )
    path = tmp_path / "initial.md"
    path.write_bytes(_FILES["initial"])
    assert await kb.build_or_load(force_rebuild=True, managed_sources={str(path): records[0]}) == {"initial"}


async def _submit_added_file(kb: KnowledgeBase, tenant: str, admission: str) -> str:
    """Admit the added file through the add-files path, or through retry after a failed first attempt."""
    common = {
        "kb_id": UUID(kb.id),
        "user_id": canonical_test_user_id("field-vector-owner"),
        "tenant_id": tenant,
        "budget_context": tenant_budget_context(tenant),
        "denied_document_ids": (),
        "denied_file_names": (),
    }
    if admission == "upload":
        submission = await submit_uploaded_source_job(sources=[_source(kb.id, "added")], replacement=None, **common)
        return submission.job_id
    async with get_async_session() as session:
        versions = await register_source_files_in_session(
            session, kb_id=UUID(kb.id), sources=[_source(kb.id, "added")], state="queued"
        )
        await session.commit()
    await fail_source_processing(
        kb_id=UUID(kb.id),
        failures=[SourceProcessingFailure(**versions[0].model_dump(), error_message="Provider unavailable")],
    )
    submission = await submit_failed_source_retry_job(versions=versions, **common)
    return submission.job_id


@pytest.mark.parametrize("admission", ["upload", "retry"])
async def test_added_file_gets_the_same_field_vectors_as_built_files(field_vector_kb, processing_tenant, admission):
    """An added or retried file must carry title and context vectors in one batched embedding request."""
    kb, embed_calls, tmp_path = field_vector_kb
    await _build_initial_file(kb, tmp_path)
    assert len(embed_calls) == 1
    build_call = embed_calls.pop()

    job_id = await _submit_added_file(kb, processing_tenant, admission)
    await process_kb_ingest_job(job_id, {"kb_id": kb.id}, processing_tenant)

    assert (await get_status(job_id))["status"] == "completed"
    assert {row.document_id: row.state for row in (await read_source_file_page(kb_id=UUID(kb.id))).sources} == {
        "initial": "indexed",
        "added": "indexed",
    }
    async with get_async_session() as session:
        rows = (
            await session.execute(
                sa.text(
                    "SELECT document_id, chunk_metadata->>'context' AS context, "  # noqa: S608 - fixture-owned table name
                    "title_embedding IS NOT NULL AS has_title, context_embedding IS NOT NULL AS has_context "
                    "FROM kb_documents WHERE kb_id = :kb_id ORDER BY document_id"
                ),
                {"kb_id": kb.id},
            )
        ).all()
    assert [tuple(row) for row in rows] == [
        ("added", _CONTEXT, True, True),
        ("initial", _CONTEXT, True, True),
    ]
    # Content, title, and context share one provider request per file, exactly as in the full build.
    assert len(embed_calls) == 1
    assert len(embed_calls[0]) == len(build_call) == 3
    assert embed_calls[0][1:] == ["Escalation Guide", _CONTEXT]
