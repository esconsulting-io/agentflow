"""Each knowledge base in a multi-KB search ranks with its own stored search weights.

PostgreSQL, KB loading and the one ranking statement are real. The storage
search call is observed, not replaced, so the test reads the weights each KB
actually sent to pgvector.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import json
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.connection import get_async_session
from agentflow_core.knowledge import multi_kb_search
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.multi_kb_search import search_knowledge_bases, search_multiple_kbs
from agentflow_core.knowledge.search_models import SearchParams
from agentflow_core.knowledge.vectordb.pgvector_db import ChunkSearchTarget
from tests.fixtures.knowledge_bases import make_knowledge_base

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


async def _kb_with_chunk(tenant: str, name: str, content: str, **settings) -> str:
    kb = make_knowledge_base(
        name=name, description="search weight isolation", tenant=tenant, source_paths=["notes.txt"], **settings
    )
    await kb.save_to_database()
    document_id = uuid.uuid4().hex
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                """
                INSERT INTO kb_documents
                    (id, kb_id, document_id, chunk_index, content, chunk_metadata, source_file, s3_key,
                             kb_cache_fingerprint, embedding_model)
                VALUES (:id, CAST(:kb_id AS uuid), :document_id, 0, :content,
                        CAST(:metadata AS jsonb), :source_file, :s3_key, :fingerprint,
                                'openai/text-embedding-3-small')
                """
            ),
            {
                "id": f"{kb.id}:{document_id}:0",
                "kb_id": kb.id,
                "document_id": document_id,
                "content": content,
                "metadata": json.dumps(
                    {"chunk_index": 0, "file_name": "notes.txt", "kb_cache_fingerprint": build_kb_cache_fingerprint(kb)}
                ),
                "source_file": "notes.txt",
                "s3_key": f"knowledge_bases/{kb.id}/notes.txt",
                "fingerprint": build_kb_cache_fingerprint(kb),
            },
        )
        await session.commit()
    return kb.id


async def test_multi_kb_search_gives_every_kb_its_own_weights(processing_tenant, monkeypatch) -> None:
    """Fails when one KB's default title or field weights reach another KB searched with the same params, or when
    a search writes KB defaults into the caller's ``SearchParams``."""
    weighted_id = await _kb_with_chunk(
        processing_tenant,
        f"weighted-{uuid.uuid4().hex[:8]}",
        "The quantum flux ledger records calibration events.",
        multi_vector_fields=["description"],
        default_title_alpha=0.9,
        default_field_alphas={"description": 0.8},
    )
    plain_id = await _kb_with_chunk(
        processing_tenant,
        f"plain-{uuid.uuid4().hex[:8]}",
        "Quantum flux readings are archived each quarter.",
        default_title_alpha=0.2,
    )
    sent_weights: dict[str, tuple[float, dict[str, float]]] = {}
    storage_search = multi_kb_search.search_chunks

    async def observed_search(targets: list[ChunkSearchTarget], **kwargs):
        for target in targets:
            sent_weights[target.kb_id] = (target.title_alpha, target.field_alphas)
        return await storage_search(targets, **kwargs)

    monkeypatch.setattr(multi_kb_search, "search_chunks", observed_search)
    weighted = await KnowledgeBase.load_from_database(weighted_id)
    plain = await KnowledgeBase.load_from_database(plain_id)
    assert weighted is not None and plain is not None
    assert get_auth_principal() is None

    try:
        params = SearchParams(query="quantum flux", search_type="keyword", top_k=5)
        response = await search_multiple_kbs(knowledge_bases=[weighted, plain], params=params)

        assert response["total_results"] == 2
        assert sent_weights == {weighted_id: (0.9, {"description": 0.8}), plain_id: (0.2, {})}

        sent_weights.clear()
        caller_params = SearchParams(query="quantum flux", search_type="keyword", top_k=5)
        await search_knowledge_bases([weighted], caller_params, limit=5)
        await search_knowledge_bases([plain], caller_params, limit=5)

        assert sent_weights == {weighted_id: (0.9, {"description": 0.8}), plain_id: (0.2, {})}
        assert (caller_params.title_alpha, caller_params.field_alphas) == (None, None)
        with pytest.raises(FrozenInstanceError):
            caller_params.title_alpha = 0.5  # type: ignore[misc]
    finally:
        await weighted.close()
        await plain.close()
        async with get_async_session() as session:
            await session.execute(
                sa.text("DELETE FROM knowledge_bases WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": [weighted_id, plain_id]},
            )
            await session.commit()
