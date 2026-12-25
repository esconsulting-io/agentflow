"""Complete image-derived source reads survive reloads and fenced publication failures.

PostgreSQL, PDF extraction, chunking, custody and the tool are real. Only the
external object store and model response are deterministic boundaries.
"""

import hashlib
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.bundled.tools.knowledge.read_kb_document import read_kb_document
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.connection import get_async_session, get_current_tenant, tenant_context
from agentflow_core.database.migration_models import Agent, AgentKnowledgeBases
from agentflow_core.exceptions import ToolError
from agentflow_core.knowledge import kb_document_reader
from agentflow_core.knowledge.kb_document_lookup import lookup_kb_document_reference
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.source_files import (
    SourceVersion,
    advance_source_generations_in_session,
    begin_source_processing,
    read_source_file_page,
)
from agentflow_core.knowledge.source_text import SourceTextReference
from agentflow_core.knowledge_errors import IndexingError
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.knowledge_base_rows import write_kb_row
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.integration.test_kb_source_creation import _stage, create_from_staged, pipeline as pipeline
from tests.unit.knowledge.test_pdf_image_ingestion import IMAGE_TEXT, _model, _pdf

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
async def owned_source_kb(requires_database, monkeypatch):
    """Own only these rows in an already migrated database; no new database or DDL.

    Each test creates the KB through ``_ingest``, which then assigns it to the reader agent.
    """
    tenant = get_current_tenant()
    kb = make_knowledge_base(
        name=f"extracted-source-test-{uuid4()}",
        description="Owned full-source read regression",
        tenant=tenant,
        source_type="pdf",
        owner_scope=ScopeRef(provider="external", scope_type="account", scope_id="account-1"),
    )
    kb.source_config = {"file": {"image_text": {"version": "pdf-page-v1", "model": "openai/gpt-5.4-mini"}}}
    agent_id = f"source-text-reader-{uuid4()}"
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
        await session.commit()
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|source-text-reader"),
        tenant_name=tenant,
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "account", "scopeId": "account-1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "provider": "external",
                "effectiveResourceBindings": [{"resourceType": "knowledge_base", "resourceId": kb.id}],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )
    set_full_context_fixture(
        tenant_id=tenant,
        bearer_token=None,
        user_id=canonical_test_user_id("auth0|source-text-reader"),
        is_tenant_admin=True,
        agent_id=agent_id,
        auth_principal=principal,
    )
    runtime = build_tool_runtime_context(
        call_id=f"source-read-{uuid4().hex}", agent_id=agent_id, tenant_id=tenant, user_id=principal.user_id
    )
    owned = SimpleNamespace(kb=kb, tenant=tenant, agent_id=agent_id, principal=principal, runtime=runtime, jobs=[])
    yield owned
    clear_context()
    await kb.close()
    async with tenant_context(tenant), get_async_session() as session:
        await session.execute(sa.text("DELETE FROM batch_jobs WHERE id = ANY(:ids)"), {"ids": owned.jobs})
        await session.execute(sa.text("DELETE FROM scoped_resource_bindings WHERE resource_id = :id"), {"id": kb.id})
        await session.execute(sa.text("DELETE FROM agents WHERE id=:id"), {"id": agent_id})
        await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id=:id"), {"id": UUID(kb.id)})
        await session.commit()


def _page_text(page: str) -> str:
    """Return a read_kb_document page's content without its line numbers."""
    body = page.split("\n**Content:**\n", 1)[1]
    return "\n".join(line.split("\t", 1)[1] for line in body.split("\n"))


async def _ingest(owned, pipeline, tmp_path, monkeypatch, *, image_text=IMAGE_TEXT):
    path = tmp_path / "mixed-source.pdf"
    _pdf(path, image_pages=1, mixed=True)
    model = _model(monkeypatch, content=image_text)
    sources = _stage(owned.kb, tmp_path, [(path.name, path.read_bytes())])
    owned.jobs.append(await create_from_staged(owned.kb, sources, pipeline.storage, owned.tenant))
    async with get_async_session() as session:
        session.add(AgentKnowledgeBases(agent_id=owned.agent_id, knowledge_base_id=UUID(owned.kb.id)))
        await session.commit()
    [row] = (await read_source_file_page(kb_id=UUID(owned.kb.id))).sources
    assert row.state == "indexed"
    return next(iter(sources.values())), model


@pytest.mark.parametrize(
    "image_text", [IMAGE_TEXT, "    " + IMAGE_TEXT + " Te[unreadable]"], ids=["clean", "partly-unreadable"]
)
async def test_full_document_read_reuses_complete_published_text_after_reload(
    owned_source_kb, pipeline, tmp_path, monkeypatch, image_text
):
    original, model = await _ingest(owned_source_kb, pipeline, tmp_path, monkeypatch, image_text=image_text)
    kb = owned_source_kb.kb
    fresh = await KnowledgeBase.load_from_database(kb.id)
    assert fresh is not None
    try:
        reference = await lookup_kb_document_reference(kb_id=kb.id, document_id=original.document_id, file_path=None)
        receipt = SourceTextReference.model_validate_json(reference["source_text"])
        assert hashlib.sha256(pipeline.stored[original.object_key]).hexdigest() == original.checksum_sha256
        assert receipt.original_key == original.object_key and receipt.original_sha256 == original.checksum_sha256
        assert receipt.processing_fingerprint == build_kb_cache_fingerprint(fresh)
        monkeypatch.setattr(kb_document_reader, "get_s3_service", lambda _tenant: pipeline.storage)
        read = await read_kb_document(f"kb://{kb.id}/{original.document_id}", runtime=owned_source_kb.runtime)
        assert "**Lines:**" in read
        read = _page_text(read)
        assert "Native procurement overview; retained verbatim." in read
        assert "Native supplier section heading" in read
        assert image_text in read
        assert model.create_chat_completion.await_count == 1
        rows = (await read_source_file_page(kb_id=UUID(kb.id))).sources
        assert [(row.document_id, row.state, row.chunk_count) for row in rows] == [(original.document_id, "indexed", 2)]
        async with get_async_session() as session:
            image_chunk = (
                await session.execute(
                    sa.text(
                        "SELECT content, chunk_metadata FROM kb_documents "
                        "WHERE kb_id=:id AND chunk_metadata->>'page_number'='2'"
                    ),
                    {"id": UUID(kb.id)},
                )
            ).one()
        assert image_text in image_chunk.content
        image_receipt = image_chunk.chunk_metadata["image_text"]["pages"][0]
        assert image_receipt["page_number"] == 2
        if "[unreadable]" in image_text:
            assert image_receipt["partly_unreadable"] is True
        else:
            assert "partly_unreadable" not in image_receipt
        # Damaged extracted bytes must not become a successful partial source read.
        saved = pipeline.stored[receipt.object_key]
        pipeline.stored[receipt.object_key] = b"X" * len(saved)
        with pytest.raises(ToolError, match="Refresh or re-ingest"):
            await read_kb_document(f"kb://{kb.id}/{original.document_id}", runtime=owned_source_kb.runtime)
        pipeline.stored[receipt.object_key] = saved
        # Admission bounds are checked before a body download.
        monkeypatch.setattr(kb_document_reader, "MAX_KB_DOCUMENT_BYTES", receipt.size_bytes - 1)
        monkeypatch.setattr(
            pipeline.storage, "download_file", lambda *_args, **_kwargs: pytest.fail("Oversized body was downloaded")
        )
        with pytest.raises(ToolError, match="too large"):
            await read_kb_document(f"kb://{kb.id}/{original.document_id}", runtime=owned_source_kb.runtime)
    finally:
        await fresh.close()


@pytest.mark.parametrize("fault", ["missing", "mixed", "cross_kb", "original_hash", "processing_policy", "scoped_off"])
async def test_inconsistent_source_text_cannot_bypass_published_original_binding(
    owned_source_kb, pipeline, tmp_path, monkeypatch, fault
):
    original, model = await _ingest(owned_source_kb, pipeline, tmp_path, monkeypatch)
    kb = owned_source_kb.kb
    async with get_async_session() as session:
        chunks = (
            (
                await session.execute(
                    sa.text("SELECT id, chunk_metadata FROM kb_documents WHERE kb_id=:id ORDER BY chunk_index"),
                    {"id": UUID(kb.id)},
                )
            )
            .mappings()
            .all()
        )
        for index, chunk in enumerate(chunks):
            metadata = dict(chunk["chunk_metadata"])
            receipt = dict(metadata["kb_source_text"])
            if fault in {"missing", "scoped_off"} or (fault == "mixed" and index == 0):
                metadata.pop("kb_source_text")
            else:
                if fault == "cross_kb":
                    receipt["object_key"] = f"knowledge_bases/{uuid4()}/extracted.txt"
                elif fault == "original_hash":
                    receipt["original_sha256"] = "0" * 64
                elif fault == "processing_policy":
                    receipt["processing_fingerprint"] = "0" * 64
                metadata["kb_source_text"] = receipt
            await session.execute(
                sa.text("UPDATE kb_documents SET chunk_metadata=CAST(:metadata AS jsonb) WHERE id=:id"),
                {"metadata": json.dumps(metadata), "id": chunk["id"]},
            )
        await session.commit()
    monkeypatch.setattr(
        kb_document_reader, "get_s3_service", lambda _tenant: pytest.fail("Invalid receipt reached storage")
    )
    if fault == "scoped_off":
        with pytest.raises(ToolError, match="Reindex the knowledge base"):
            await read_kb_document(f"kb://{kb.id}/{original.document_id}", runtime=owned_source_kb.runtime)
        principal = owned_source_kb.principal.model_copy(
            update={
                "runtime_context": {
                    "effectiveConfigDetail": {
                        **owned_source_kb.principal.runtime_context["effectiveConfigDetail"],
                        "resourceDecisions": [
                            {
                                "version": "v1",
                                "resource_type": "managed_file",
                                "resource_id": f"{kb.id}/{original.document_id}",
                                "strategy": "partitioned",
                                "binding_action": "remove",
                                "enabled": False,
                                "scope_type": "account",
                                "scope_id": "account-1",
                                "registered": True,
                            }
                        ],
                    }
                }
            }
        )
        set_full_context_fixture(
            tenant_id=owned_source_kb.tenant,
            bearer_token=None,
            user_id=principal.user_id,
            is_tenant_admin=True,
            agent_id=owned_source_kb.agent_id,
            auth_principal=principal,
        )
    with pytest.raises(
        ToolError, match="KB document not found" if fault == "scoped_off" else "Reindex the knowledge base"
    ) as error:
        await read_kb_document(f"kb://{kb.id}/{original.document_id}", runtime=owned_source_kb.runtime)
    if fault == "scoped_off":
        assert error.value.error_type == "NOT_FOUND"
    assert model.create_chat_completion.await_count == 1


@pytest.mark.parametrize("ingestion", ["rebuild", "incremental"])
async def test_failed_extracted_text_upload_preserves_the_previous_complete_projection(
    owned_source_kb, pipeline, tmp_path, monkeypatch, ingestion
):
    original, model = await _ingest(owned_source_kb, pipeline, tmp_path, monkeypatch)
    kb = owned_source_kb.kb
    before = await lookup_kb_document_reference(kb_id=kb.id, document_id=original.document_id, file_path=None)
    retained = (await read_source_file_page(kb_id=UUID(kb.id))).sources[0]
    async with get_async_session() as session:
        versions = await advance_source_generations_in_session(
            session,
            kb_id=UUID(kb.id),
            versions=[SourceVersion(document_id=retained.document_id, generation=retained.generation)],
        )
        await session.commit()
    records = await begin_source_processing(
        kb_id=UUID(kb.id),
        versions=versions,
        processing_fingerprint=build_kb_cache_fingerprint(kb),
    )
    path = tmp_path / "reindex.pdf"
    path.write_bytes(pipeline.stored[original.object_key])

    async def failed_upload(*_args, **_kwargs):
        raise ConnectionError("object store interrupted")

    monkeypatch.setattr(pipeline.storage, "upload_bytes", failed_upload)
    with pytest.raises(ConnectionError, match="interrupted"):
        if ingestion == "rebuild":
            await kb.build_or_load(force_rebuild=True, managed_sources={str(path): records[0]})
        else:

            async def download(_key):
                return str(path)

            monkeypatch.setattr(
                "agentflow_core.knowledge.knowledge_base.get_s3_service",
                lambda _tenant: SimpleNamespace(download_kb_file=download),
            )
            await kb.process_file_incrementally(original.object_key, force_reprocess=True, source_record=records[0])
    after = await lookup_kb_document_reference(kb_id=kb.id, document_id=original.document_id, file_path=None)
    assert after == before
    monkeypatch.setattr(kb_document_reader, "get_s3_service", lambda _tenant: pipeline.storage)
    read = _page_text(await read_kb_document(f"kb://{kb.id}/{original.document_id}", runtime=owned_source_kb.runtime))
    assert IMAGE_TEXT in read and "Native procurement overview; retained verbatim." in read
    assert model.create_chat_completion.await_count == 1  # Retry reused vision; neither read repeated it.


async def test_incremental_image_failure_cannot_publish_empty_or_replace_prior_evidence(
    owned_source_kb, pipeline, tmp_path, monkeypatch
):
    original, _model_service = await _ingest(owned_source_kb, pipeline, tmp_path, monkeypatch)
    kb = owned_source_kb.kb
    before = await lookup_kb_document_reference(kb_id=kb.id, document_id=original.document_id, file_path=None)
    retained = (await read_source_file_page(kb_id=UUID(kb.id))).sources[0]
    kb.source_config = {"file": {"image_text": {"version": "pdf-page-v1", "model": "openai/gpt-5.4"}}}
    await write_kb_row(kb)
    async with get_async_session() as session:
        versions = await advance_source_generations_in_session(
            session,
            kb_id=UUID(kb.id),
            versions=[SourceVersion(document_id=retained.document_id, generation=retained.generation)],
        )
        await session.commit()
    records = await begin_source_processing(
        kb_id=UUID(kb.id), versions=versions, processing_fingerprint=build_kb_cache_fingerprint(kb)
    )
    path = tmp_path / "retry.pdf"
    path.write_bytes(pipeline.stored[original.object_key])

    async def download(_key):
        return str(path)

    monkeypatch.setattr(
        "agentflow_core.knowledge.knowledge_base.get_s3_service",
        lambda _tenant: SimpleNamespace(download_kb_file=download),
    )
    model = _model(monkeypatch, finish="length")
    embedding_count = len(pipeline.embeddings)
    with pytest.raises(IndexingError, match="did not finish"):
        await kb.process_file_incrementally(original.object_key, force_reprocess=True, source_record=records[0])
    assert await lookup_kb_document_reference(kb_id=kb.id, document_id=original.document_id, file_path=None) == before
    after = (await read_source_file_page(kb_id=UUID(kb.id))).sources[0]
    assert (after.state, after.published_generation, after.chunk_count) == (
        "processing",
        retained.published_generation,
        retained.chunk_count,
    )
    assert model.create_chat_completion.await_count == 1 and len(pipeline.embeddings) == embedding_count
