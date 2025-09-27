#!/usr/bin/env python3
"""
Unit test for the describe_kb_metadata tool.
"""

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.slow]

from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase
from tools.internal.retrieval import describe_kb_metadata


@pytest.mark.asyncio
async def test_describe_kb_metadata_basic(tmp_path):
    kb = KnowledgeBase(
        name="schema_kb",
        description="KB for schema tool",
        source_paths=[],
        vector_db_type="faiss",
    )
    await KnowledgeBase.register(kb, auto_initialize=True)

    docs: list[Document] = [
        Document(
            id="s1",
            content="AI roadmap",
            metadata={"category": "product", "language": "en"},
        ),
        Document(
            id="s2",
            content="Finance report",
            metadata={"category": "finance", "language": "en"},
        ),
    ]
    embeddings = await kb.embedder.embed_documents([d.content for d in docs])
    await kb.vector_db.add_documents(docs, embeddings)

    df = await describe_kb_metadata(kb_ids=[kb.id])
    # Check essential columns exist
    assert set(
        ["kb_id", "kb_name", "field", "types", "coverage_pct", "example"]
    ).issubset(set(df.columns))

    KnowledgeBase.clear()
