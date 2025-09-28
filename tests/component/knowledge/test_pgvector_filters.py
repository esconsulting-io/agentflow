#!/usr/bin/env python3
"""
PGVector filter tests

Validates JSON DSL filtering and filters_sql pushdown for the PGVector backend.
Skips when PG is not configured (no PG_DSN and no PG_HOST/PORT/USER/PASSWORD/DATABASE).
"""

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
@pytest.mark.integration
@pytest.mark.skipif(
    not _pg_available(),
    reason="PG not configured; set PG_DSN or PG_* env vars to enable",
)
async def test_pgvector_json_dsl_and_filters_sql(tmp_path):
    # Create a KB configured for pgvector
    kb = KnowledgeBase(
        name="test_pg_kb",
        description="Test KB for PGVector filters",
        source_paths=[],  # we'll add docs directly to the vector DB
        vector_db_type="pgvector",
        search_type="hybrid",
    )
    await KnowledgeBase.register(kb, auto_initialize=True)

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
    await kb.vector_db.add_documents(docs, embeddings)

    # JSON DSL filter: category exact and date range via $or mapping (created_date)
    res1 = await kb.search(
        query="financial report",
        top_k=5,
        search_type="semantic",
        similarity_threshold=0.0,
        metadata_filters={
            "$and": [
                {"category": "finance"},
                {"created_date": {"$gte": "2023-01-01", "$lte": "2023-12-31"}},
            ]
        },
    )
    ids1 = {r.id for r in res1}
    assert "a1" in ids1 and "a2" not in ids1

    # filters_sql pushdown: region = 'EU'
    res2 = await kb.search(
        query="financial",
        top_k=5,
        search_type="semantic",
        similarity_threshold=0.0,
        metadata_filters={"category": "finance"},
        filters_sql="metadata->>'region' = 'EU'",
    )
    ids2 = {r.id for r in res2}
    assert "a2" in ids2 and "a1" not in ids2

    # Cleanup registry for isolation
    KnowledgeBase.clear()
