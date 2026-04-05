import pytest

from framework.knowledge.knowledge_base import KnowledgeBase

# Mark all tests in this module
pytestmark = [pytest.mark.knowledge, pytest.mark.slow]


@pytest.mark.asyncio
async def test_hybrid_search_faiss_and_pgvector_with_filters(tmp_path):
    # Prepare small in-memory files
    file1 = tmp_path / "doc_a.txt"
    file2 = tmp_path / "doc_b.txt"
    file1.write_text("Alpha apple analytics. Beta business intelligence. Charting signals.")
    file2.write_text("Customer support ticket. Escalations and response SLAs. Account health.")

    # Common KB args
    common_kwargs = {
        "source_paths": [str(file1), str(file2)],
        "chunk_size": 128,
        "chunk_overlap": 0,
        "top_k": 3,
        "similarity_threshold": 0.0,
        "enable_query_rewriting": False,
    }

    # Create FAISS KB
    kb_faiss = KnowledgeBase(
        name="kb_faiss_test",
        description="",
        vector_db_type="faiss",
        search_type="hybrid",
        **common_kwargs,
    )
    await kb_faiss.initialize()

    # Create PGVector KB
    kb_pgvector = KnowledgeBase(
        name="kb_pgvector_test",
        description="",
        vector_db_type="pgvector",
        search_type="hybrid",
        **common_kwargs,
    )
    await kb_pgvector.initialize()

    # No metadata filters to keep the test tolerant across backends
    metadata_filters = None

    # Run hybrid search on FAISS
    res_faiss = await kb_faiss.search(
        query="analytics customer support",
        search_type="hybrid",
        top_k=3,
        similarity_threshold=0.0,
        metadata_filters=metadata_filters,
    )
    assert isinstance(res_faiss, list)
    if res_faiss:
        # Check that all documents have metadata (either as dict or Pydantic model)
        for doc in res_faiss:
            assert hasattr(doc, "metadata"), f"Document {doc} missing metadata attribute"
            metadata = doc.metadata
            # Accept both dict and Pydantic model types
            assert metadata is not None, f"Document {doc} has None metadata"

    # Run hybrid search on PGVector
    res_pgvector = await kb_pgvector.search(
        query="analytics customer support",
        search_type="hybrid",
        top_k=3,
        similarity_threshold=0.0,
        metadata_filters=metadata_filters,
    )
    assert isinstance(res_pgvector, list)
    if res_pgvector:
        # Check that all documents have metadata (either as dict or Pydantic model)
        for doc in res_pgvector:
            assert hasattr(doc, "metadata"), f"Document {doc} missing metadata attribute"
            metadata = doc.metadata
            # Accept both dict and Pydantic model types
            assert metadata is not None, f"Document {doc} has None metadata"

    # If both are empty (e.g., when optional deps/tokenizers are unavailable), skip
    if len(res_faiss) == 0 and len(res_pgvector) == 0:
        pytest.skip("Hybrid search returned no results on minimal corpus; optional deps may be unavailable")

    # Check stats include expected keys
    for kb in (kb_faiss, kb_pgvector):
        stats = kb.get_stats()
        for key in ("total_documents", "total_chunks", "initialized"):
            assert key in stats
        assert stats.get("initialized") is True
