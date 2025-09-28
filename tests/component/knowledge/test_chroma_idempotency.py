#!/usr/bin/env python3
"""
Chroma idempotency tests

Validates that rebuilding the same KB with Chroma does not create duplicates
after switching to upsert.
"""

import os

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.slow]


def _chroma_available() -> bool:
    try:
        import chromadb  # noqa: F401

        return True
    except Exception:
        return False


@pytest.mark.asyncio
@pytest.mark.skipif(not _chroma_available(), reason="ChromaDB not installed")
async def test_chroma_rebuild_is_idempotent(tmp_path):
    from framework.knowledge.knowledge_base import KnowledgeBase

    # Create minimal sample files
    f1 = tmp_path / "doc1.txt"
    f2 = tmp_path / "doc2.txt"
    # Create sufficiently long content to pass default min_tokens_per_chunk (50)
    long_text_1 = " ".join(["Alpha beta gamma"] * 60)
    long_text_2 = " ".join(["Delta epsilon zeta"] * 60)
    f1.write_text(long_text_1)
    f2.write_text(long_text_2)

    kb = KnowledgeBase(
        name=f"test_chroma_kb_{os.getpid()}",
        description="Chroma idempotency test KB",
        source_paths=[str(f1), str(f2)],
        vector_db_type="chroma",
        search_type="semantic",
        top_k=5,
        similarity_threshold=0.0,
    )

    # First build
    await kb.initialize()
    stats1 = kb.get_stats()
    count1 = stats1.get("total_documents", 0)
    assert count1 >= 2  # At least two chunks total from two docs

    # Rebuild/load again - should not duplicate
    await kb.build_or_load()
    stats2 = kb.get_stats()
    count2 = stats2.get("total_documents", 0)
    assert count2 == count1

    # Sanity search should not raise
    res = await kb.search("test document", top_k=3, similarity_threshold=0.0)
    assert isinstance(res, list)
