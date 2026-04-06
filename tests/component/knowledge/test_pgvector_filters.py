import os
import uuid

import pytest

from framework.knowledge import kb_registry
from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase

#!/usr/bin/env python3
"""
PGVector filter tests
Validates JSON DSL filtering and filters_sql pushdown for the PGVector backend.
Skips when DATABASE_URL is not configured.
"""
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
async def test_pgvector_json_dsl_and_filters_sql(_tmp_path):
    # Create a KB configured for pgvector
    kb = KnowledgeBase(
        name=f"test_pg_kb_{uuid.uuid4().hex[:8]}",
        description="Test KB for PGVector filters",
        source_paths=[],  # we'll add docs directly to the vector DB
        vector_db_type="pgvector",
    )
    await kb_registry.register(kb, auto_initialize=True)

    # Create and add a few documents directly to the vector DB
    docs: list[Document] = [
        Document(
            id="a1",
            content="Q1 2023 financial report revenue up",
            metadata={
                "category": "finance",
                "created_date": "2023-03-31",
                "region": "US",
            },
        ),
        Document(
            id="a2",
            content="Q2 2024 financial outlook guidance",
            metadata={
                "category": "finance",
                "created_date": "2024-06-30",
                "region": "EU",
            },
        ),
        Document(
            id="b1",
            content="Product roadmap artificial intelligence features",
            metadata={
                "category": "product",
                "created_date": "2024-02-01",
                "region": "US",
            },
        ),
    ]

    contents = [d.content for d in docs]
    embeddings = await kb.embedder.embed_documents(contents)
    await kb.vector_db.add_document_chunks(
        document_id="filter_test_doc",
        chunks=docs,
        embeddings=embeddings,
        file_hash="testhash",
        source_file="test.txt",
    )

    from framework.knowledge.search_models import SearchParams

    # JSON DSL filter: category exact and date range via $or mapping (created_date)
    res1 = await kb.search(
        query="financial report",
        params=SearchParams(
            top_k=5,
            similarity_threshold=0.0,
            metadata_filters={
                "$and": [
                    {"category": "finance"},
                    {"created_date": {"$gte": "2023-01-01", "$lte": "2023-12-31"}},
                ]
            },
        ),
    )
    # Should return only finance docs from 2023 (a1 content)
    contents1 = [r.content for r in res1]
    assert any("Q1 2023" in c for c in contents1), "Should find Q1 2023 finance doc"
    assert not any("Q2 2024" in c for c in contents1), "Should NOT find 2024 doc (date filter)"

    # filters_sql pushdown: region = 'EU'
    res2 = await kb.search(
        query="financial",
        params=SearchParams(
            top_k=5,
            similarity_threshold=0.0,
            metadata_filters={"category": "finance"},
            filters_sql="chunk_metadata->>'region' = 'EU'",
        ),
    )
    contents2 = [r.content for r in res2]
    assert any("Q2 2024" in c for c in contents2), "Should find EU doc"
    assert not any("Q1 2023" in c for c in contents2), "Should NOT find US doc (region filter)"

    # Cleanup registry for isolation
    kb_registry.clear()
