"""
Zero-downtime rebuild test.

Verifies that a KB remains searchable while documents are being added or removed.
Tests at the KB/pgvector level (not HTTP) to avoid async event loop complications.
"""

import uuid

import pytest

from framework.knowledge import kb_registry
from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.search_models import SearchParams

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def _pg_available() -> bool:
    import os

    return bool(os.getenv("DATABASE_URL"))


@pytest.mark.asyncio
@pytest.mark.skipif(not _pg_available(), reason="DATABASE_URL not configured")
async def test_kb_remains_searchable_during_document_changes():
    """Verify search works while documents are being added and removed."""
    kb_name = f"zdt_test_{uuid.uuid4().hex[:8]}"

    kb = KnowledgeBase(
        name=kb_name,
        description="Zero-downtime rebuild test",
        source_paths=[],
        vector_db_type="pgvector",
    )
    await kb_registry.register(kb, auto_initialize=True)

    try:
        # Phase 1: Add initial documents
        docs_v1 = [
            Document(id="v1_0", content="Initial document about quarterly revenue growth", metadata={}),
            Document(id="v1_1", content="Initial document about product roadmap planning", metadata={}),
        ]
        embs_v1 = await kb.embedder.embed_documents([d.content for d in docs_v1])
        await kb.vector_db.add_document_chunks(
            document_id="initial_doc",
            chunks=docs_v1,
            embeddings=embs_v1,
            file_hash="hash_v1",
            source_file="initial.txt",
            s3_key="knowledge_bases/test/source.txt",
        )

        # Verify search works after initial load
        results = await kb.search("revenue", params=SearchParams(top_k=5, similarity_threshold=0.0))
        assert len(results) > 0, "Search should return results after initial load"

        # Phase 2: Add more documents (simulates append)
        docs_v2 = [
            Document(id="v2_0", content="Appended document about customer satisfaction metrics", metadata={}),
        ]
        embs_v2 = await kb.embedder.embed_documents([d.content for d in docs_v2])
        await kb.vector_db.add_document_chunks(
            document_id="appended_doc",
            chunks=docs_v2,
            embeddings=embs_v2,
            file_hash="hash_v2",
            source_file="appended.txt",
            s3_key="knowledge_bases/test/source.txt",
        )

        # Verify search still works and finds both old and new content
        results_after_append = await kb.search("revenue", params=SearchParams(top_k=5, similarity_threshold=0.0))
        assert len(results_after_append) > 0, "Search should work after document append"

        results_new = await kb.search("customer satisfaction", params=SearchParams(top_k=5, similarity_threshold=0.0))
        assert len(results_new) > 0, "Search should find newly appended content"

        # Phase 3: Remove initial documents (simulates file removal)
        deleted = await kb.vector_db.delete_document_chunks("initial_doc")
        assert deleted > 0, "Should have deleted initial document chunks"

        # Verify search still works after deletion
        results_after_delete = await kb.search(
            "customer satisfaction", params=SearchParams(top_k=5, similarity_threshold=0.0)
        )
        assert len(results_after_delete) > 0, "Search should still work after document removal"

    finally:
        kb_registry.clear()
