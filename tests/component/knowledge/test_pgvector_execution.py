#!/usr/bin/env python3
"""
PGVector execution smoke test

Validates that semantic search path executes without SQL placeholder errors
when DATABASE_URL is configured. Skipped if DATABASE_URL isn't configured.
"""

import os
import uuid

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.slow]


def _pg_available() -> bool:
    """Check if DATABASE_URL is configured for PGVector tests."""
    return bool(os.getenv("DATABASE_URL"))


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.skipif(
    not _pg_available(),
    reason="DATABASE_URL not configured; set DATABASE_URL to enable PGVector tests",
)
async def test_pgvector_semantic_executes_without_placeholder_error():
    from framework.knowledge import kb_registry
    from framework.knowledge.base import Document
    from framework.knowledge.knowledge_base import KnowledgeBase

    kb = KnowledgeBase(
        name=f"test_pg_exec_{uuid.uuid4().hex[:8]}",
        description="PG exec test",
        source_paths=[],
        vector_db_type="pgvector",
    )
    await kb_registry.register(kb, auto_initialize=True)

    # Insert docs via add_document_chunks (handles canonical IDs and metadata)
    docs = [
        Document(id="p1", content="Quarterly revenue increased", metadata={"category": "finance"}),
        Document(id="p2", content="Product launch roadmap", metadata={"category": "product"}),
    ]
    embs = await kb.embedder.embed_documents([d.content for d in docs])
    await kb.vector_db.add_document_chunks(
        document_id="test_doc",
        chunks=docs,
        embeddings=embs,
        file_hash="testhash",
        source_file="test.txt",
        s3_key="knowledge_bases/test/source.txt",
    )

    from framework.knowledge.search_models import SearchParams

    # Execute semantic search with blending knobs to traverse placeholder logic
    res = await kb.search(
        query="revenue",
        params=SearchParams(
            search_type="semantic",
            similarity_threshold=0.0,
            title_alpha=0.2,
            field_alphas={"summary": 0.1},
            top_k=5,
        ),
    )
    assert isinstance(res, list)

    kb_registry.clear()
