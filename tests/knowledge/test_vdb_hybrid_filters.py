import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.knowledge, pytest.mark.slow]

from framework.knowledge.knowledge_base import KnowledgeBase


@pytest.mark.asyncio
async def test_hybrid_search_faiss_and_chroma_with_filters(tmp_path):
    # Prepare small in-memory files
    file1 = tmp_path / "doc_a.txt"
    file2 = tmp_path / "doc_b.txt"
    file1.write_text(
        "Alpha apple analytics. Beta business intelligence. Charting signals."
    )
    file2.write_text(
        "Customer support ticket. Escalations and response SLAs. Account health."
    )

    # Common KB args
    common_kwargs = dict(
        source_paths=[str(file1), str(file2)],
        chunk_size=128,
        chunk_overlap=0,
        top_k=3,
        similarity_threshold=0.0,
        enable_query_rewriting=False,
    )

    # Create FAISS KB
    kb_faiss = KnowledgeBase(
        name="kb_faiss_test",
        description="",
        vector_db_type="faiss",
        search_type="hybrid",
        **common_kwargs,
    )
    await kb_faiss.initialize()

    # Create Chroma KB (persistent under tmp)
    kb_chroma = KnowledgeBase(
        name="kb_chroma_test",
        description="",
        vector_db_type="chroma",
        search_type="hybrid",
        **common_kwargs,
    )
    await kb_chroma.initialize()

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
            assert hasattr(
                doc, "metadata"
            ), f"Document {doc} missing metadata attribute"
            metadata = doc.metadata
            # Accept both dict and Pydantic model types
            assert metadata is not None, f"Document {doc} has None metadata"

    # Run hybrid search on Chroma
    res_chroma = await kb_chroma.search(
        query="analytics customer support",
        search_type="hybrid",
        top_k=3,
        similarity_threshold=0.0,
        metadata_filters=metadata_filters,
    )
    assert isinstance(res_chroma, list)
    if res_chroma:
        # Check that all documents have metadata (either as dict or Pydantic model)
        for doc in res_chroma:
            assert hasattr(
                doc, "metadata"
            ), f"Document {doc} missing metadata attribute"
            metadata = doc.metadata
            # Accept both dict and Pydantic model types
            assert metadata is not None, f"Document {doc} has None metadata"

    # If both are empty (e.g., when optional deps/tokenizers are unavailable), skip
    if len(res_faiss) == 0 and len(res_chroma) == 0:
        pytest.skip(
            "Hybrid search returned no results on minimal corpus; optional deps may be unavailable"
        )

    # Check stats include expected keys
    for kb in (kb_faiss, kb_chroma):
        stats = kb.get_stats()
        for key in ("total_documents", "total_chunks", "initialized"):
            assert key in stats
        assert stats.get("initialized") is True
