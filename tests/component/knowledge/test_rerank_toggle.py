#!/usr/bin/env python3
"""
Test toggling reranking via additional_params and retrieval tool arguments.
"""

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.slow]

from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase


@pytest.mark.asyncio
async def test_rerank_toggle(tmp_path):
    # Provide a minimal dummy source path to satisfy KB initialization
    import os
    import tempfile

    tmpdir = tempfile.mkdtemp()
    src_file = os.path.join(tmpdir, "doc.txt")
    with open(src_file, "w", encoding="utf-8") as f:
        f.write("alpha beta gamma\n")

    kb = KnowledgeBase(
        name="rerank_kb",
        description="KB for rerank toggle",
        source_paths=[src_file],
        enable_reranking=False,  # disabled at KB level
    )
    await KnowledgeBase.register(kb, auto_initialize=True)

    docs: list[Document] = [
        Document(id="r1", content="alpha beta gamma", metadata={}),
        Document(id="r2", content="gamma beta alpha", metadata={}),
    ]
    embeddings = await kb.embedder.embed_documents([d.content for d in docs])
    await kb.vector_db.add_documents(docs, embeddings)

    # Search with explicit rerank True should not error (may change order depending on model)
    res = await kb.search(
        query="alpha",
        top_k=2,
        similarity_threshold=0.0,
        rerank=True,
        reranker_model="sentence-transformers/all-MiniLM-L6-v2",
    )
    assert len(res) == 2

    KnowledgeBase.clear()
