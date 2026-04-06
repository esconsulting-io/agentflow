#!/usr/bin/env python3
import os
import uuid

import pytest

from framework.knowledge import kb_registry
from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.slow]


def _pg_available() -> bool:
    """Check if DATABASE_URL is configured for PGVector tests."""
    return bool(os.getenv("DATABASE_URL"))


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _pg_available(),
    reason="DATABASE_URL not configured; set DATABASE_URL to enable PGVector tests",
)
async def test_pgvector_hybrid_prefers_keyword_when_semantic_filtered(_tmp_path):
    kb = KnowledgeBase(
        name=f"pg_hybrid_kb_{uuid.uuid4().hex[:8]}",
        description="PG hybrid test",
        source_paths=[],
        vector_db_type="pgvector",
    )
    await kb_registry.register(kb, auto_initialize=True)

    docs: list[Document] = [
        Document(id="kw1", content="rarekeyword_xyz only here", metadata={}),
        Document(id="kw2", content="another document with generic text", metadata={}),
    ]
    embeddings = await kb.embedder.embed_documents([d.content for d in docs])
    await kb.vector_db.add_document_chunks(
        document_id="hybrid_test",
        chunks=docs,
        embeddings=embeddings,
        file_hash="testhash",
        source_file="test.txt",
    )

    # Use a very high similarity_threshold to eliminate semantic results,
    # ensuring hybrid returns BM25-only results.
    from framework.knowledge.search_models import SearchParams

    results = await kb.search(
        query="rarekeyword_xyz",
        params=SearchParams(top_k=3, similarity_threshold=0.99),
    )
    assert len(results) > 0
    # Top result should contain the rare keyword
    assert "rarekeyword_xyz" in results[0].content

    kb_registry.clear()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _pg_available(),
    reason="DATABASE_URL not configured; set DATABASE_URL to enable PGVector tests",
)
async def test_pgvector_multivector_title_alpha_affects_ranking(_tmp_path):
    kb = KnowledgeBase(
        name=f"pg_multivector_kb_{uuid.uuid4().hex[:8]}",
        description="PG multi-vector test",
        source_paths=[],
        vector_db_type="pgvector",
        multi_vector_fields=["title"],
    )
    await kb_registry.register(kb, auto_initialize=True)

    # Two docs with similar bodies but different titles
    d1 = Document(
        id="t1",
        content="report summary and analysis",
        metadata={"title": "Alpha Topic", "document_uuid": "testdoc", "chunk_index": 0},
    )
    d2 = Document(
        id="t2",
        content="report summary and analysis",
        metadata={"title": "Beta Topic", "document_uuid": "testdoc", "chunk_index": 1},
    )
    docs = [d1, d2]

    body_embs = await kb.embedder.embed_documents([d.content for d in docs])
    title_embs = await kb.embedder.embed_documents([d.metadata.get("title", "") for d in docs])

    # Insert with explicit title embeddings so PG creates/uses title column
    await kb.vector_db.add_document_chunks(
        document_id="multivec_test",
        chunks=docs,
        embeddings=body_embs,
        file_hash="testhash",
        source_file="test.txt",
        title_embeddings=title_embs,
    )

    # Query emphasizes title via title_alpha, with query title embedding similar to d1
    query = "Alpha Topic"
    query_body_emb = await kb.embedder.embed_query(query)
    await kb.embedder.embed_query(query)

    results = await kb.vector_db.search(
        query_embedding=query_body_emb,
        top_k=2,
        threshold=0.0,
        query=query,
        title_alpha=0.8,
    )
    # Expect doc with "Alpha Topic" title to rank above "Beta Topic" due to title match
    assert len(results) >= 2
    assert results[0][0].metadata.get("title") == "Alpha Topic"

    kb_registry.clear()
