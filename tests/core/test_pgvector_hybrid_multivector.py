#!/usr/bin/env python3
import os

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.slow]

from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase


def _pg_available() -> bool:
    if os.getenv("PG_DSN"):
        return True
    required = ["PG_HOST", "PG_DATABASE", "PG_USER"]
    return all(os.getenv(k) for k in required)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _pg_available(),
    reason="PG not configured; set PG_DSN or PG_* env vars to enable",
)
async def test_pgvector_hybrid_prefers_keyword_when_semantic_filtered(tmp_path):
    kb = KnowledgeBase(
        name="pg_hybrid_kb",
        description="PG hybrid test",
        source_paths=[],
        vector_db_type="pgvector",
        search_type="hybrid",
    )
    await KnowledgeBase.register(kb, auto_initialize=True)

    docs: list[Document] = [
        Document(id="kw1", content="rarekeyword_xyz only here"),
        Document(id="kw2", content="another document with generic text"),
    ]
    embeddings = await kb.embedder.embed_documents([d.content for d in docs])
    await kb.vector_db.add_documents(docs, embeddings)

    # Use a very high similarity_threshold to eliminate semantic results,
    # ensuring hybrid returns BM25-only results.
    results = await kb.search(
        query="rarekeyword_xyz",
        top_k=3,
        search_type="hybrid",
        similarity_threshold=0.99,
    )
    assert len(results) > 0
    # Top result should be keyword-sourced
    assert results[0].metadata.get("source") == "keyword"
    assert results[0].id == "kw1"


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _pg_available(),
    reason="PG not configured; set PG_DSN or PG_* env vars to enable",
)
async def test_pgvector_multivector_title_alpha_affects_ranking(tmp_path):
    kb = KnowledgeBase(
        name="pg_multivector_kb",
        description="PG multi-vector test",
        source_paths=[],
        vector_db_type="pgvector",
        search_type="semantic",
        enable_multi_vector=True,
        multi_vector_fields=["title"],
    )
    await KnowledgeBase.register(kb, auto_initialize=True)

    # Two docs with similar bodies but different titles
    d1 = Document(
        id="t1",
        content="report summary and analysis",
        metadata={"title": "Alpha Topic"},
    )
    d2 = Document(
        id="t2", content="report summary and analysis", metadata={"title": "Beta Topic"}
    )
    docs = [d1, d2]

    body_embs = await kb.embedder.embed_documents([d.content for d in docs])
    title_embs = await kb.embedder.embed_documents(
        [d.metadata.get("title", "") for d in docs]
    )

    # Insert with explicit title embeddings so PG creates/uses title column
    await kb.vector_db.add_documents(docs, body_embs, title_embeddings=title_embs)

    # Query emphasizes title via title_alpha, with query title embedding similar to d1
    query = "Alpha Topic"
    query_body_emb = await kb.embedder.embed_query(query)
    query_title_emb = await kb.embedder.embed_query(query)

    results = await kb.vector_db.search(
        query_embedding=query_body_emb,
        top_k=2,
        threshold=0.0,
        query=query,
        search_type="semantic",
        title_alpha=0.8,
        query_title_embedding=query_title_emb,
    )
    # Expect t1 to rank above t2 due to title match
    assert len(results) >= 2
    assert results[0][0].id == "t1"
