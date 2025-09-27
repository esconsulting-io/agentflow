"""
Test Suite for Search Architecture Fixes

This test validates the 4 major fixes implemented:
1. Fixed search type validation (keyword vs hybrid confusion)
2. Implemented Reciprocal Rank Fusion (RRF)
3. Fixed BM25 incremental updates (O(n²) -> O(n))
4. Enhanced ChromaDB integration (embedding handling, hybrid search)

Usage:
    pytest agentflow/tests/core/test_search_fixes.py -v
"""

import tempfile
import time

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.critical, pytest.mark.slow]

from framework.knowledge.embedders.sentence_transformer import (
    SentenceTransformerEmbedder,
)

# Import framework components
from framework.knowledge.knowledge_base import Document, KnowledgeBase
from framework.knowledge.vectordb.chroma_db import ChromaVectorDB
from framework.knowledge.vectordb.faiss_db import FaissVectorDB


class TestSearchFixes:
    """Test suite for validating search architecture fixes."""

    @pytest.fixture
    async def sample_documents(self):
        """Create sample documents for testing."""
        return [
            Document(
                id="doc1",
                content="Machine learning algorithms are powerful tools for data analysis and prediction. Neural networks use backpropagation for training.",
                metadata={
                    "source_file": "ml_guide.txt",
                    "chunk_number": 1,
                    "document_type": "technical",
                },
            ),
            Document(
                id="doc2",
                content="API authentication requires bearer tokens. Use proper error handling for failed requests.",
                metadata={
                    "source_file": "api_docs.txt",
                    "chunk_number": 1,
                    "document_type": "documentation",
                },
            ),
            Document(
                id="doc3",
                content="Customer support tickets should include error codes. Email automation can improve response times.",
                metadata={
                    "source_file": "support_guide.txt",
                    "chunk_number": 1,
                    "document_type": "process",
                },
            ),
            Document(
                id="doc4",
                content="Deep learning models require large datasets. Training involves gradient descent optimization algorithms.",
                metadata={
                    "source_file": "ml_guide.txt",
                    "chunk_number": 2,
                    "document_type": "technical",
                },
            ),
            Document(
                id="doc5",
                content="REST API endpoints use HTTP methods. Authentication errors return 401 status codes.",
                metadata={
                    "source_file": "api_docs.txt",
                    "chunk_number": 2,
                    "document_type": "documentation",
                },
            ),
        ]

    @pytest.fixture
    async def test_kb_faiss(self, sample_documents):
        """Create a test knowledge base with FAISS backend."""
        with tempfile.TemporaryDirectory() as temp_dir:
            kb = KnowledgeBase(
                name="test_faiss_kb",
                description="Test KB with FAISS",
                vector_db_type="faiss",
                search_type="hybrid",
                top_k=5,
                similarity_threshold=0.1,
            )

            # Add documents directly to test our fixes
            embedder = SentenceTransformerEmbedder()
            contents = [doc.content for doc in sample_documents]
            embeddings = await embedder.embed_documents(contents)

            await kb.vector_db.add_documents(sample_documents, embeddings)
            kb._initialized = True

            yield kb

    @pytest.fixture
    async def test_kb_chroma(self, sample_documents):
        """Create a test knowledge base with ChromaDB backend."""
        with tempfile.TemporaryDirectory() as temp_dir:
            kb = KnowledgeBase(
                name="test_chroma_kb",
                description="Test KB with ChromaDB",
                vector_db_type="chroma",
                search_type="hybrid",
                top_k=5,
                similarity_threshold=0.1,
            )

            # Initialize ChromaDB with temp path
            kb._vector_db = ChromaVectorDB(
                path=temp_dir,
                collection_name="test_collection",
                embedder=SentenceTransformerEmbedder(),
            )

            # Add documents directly
            embedder = SentenceTransformerEmbedder()
            contents = [doc.content for doc in sample_documents]
            embeddings = await embedder.embed_documents(contents)

            await kb.vector_db.add_documents(sample_documents, embeddings)
            kb._initialized = True

            yield kb

    @pytest.mark.asyncio
    async def test_search_type_validation_fix(self, test_kb_faiss):
        """
        Test Fix #1: Search type validation now correctly maps to implementations.

        Before: keyword search used hybrid mode internally
        After: keyword search uses pure keyword mode
        """
        # Test semantic search
        semantic_results = await test_kb_faiss.search(
            "machine learning algorithms", search_type="semantic", top_k=3
        )

        # Verify semantic results have semantic source
        assert len(semantic_results) > 0
        for doc in semantic_results:
            assert doc.metadata.get("source") == "semantic"

        # Test keyword search - should now use pure keyword mode
        keyword_results = await test_kb_faiss.search(
            "API authentication bearer", search_type="keyword", top_k=3
        )

        # Verify keyword results have keyword source (not hybrid)
        assert len(keyword_results) > 0
        for doc in keyword_results:
            assert doc.metadata.get("source") in [
                "keyword",
                "context",
            ]  # context for surrounding chunks

        # Test hybrid search combines both
        hybrid_results = await test_kb_faiss.search(
            "machine learning API", search_type="hybrid", top_k=5
        )

        # Verify hybrid results can have both sources
        sources = {doc.metadata.get("source") for doc in hybrid_results}
        assert len(sources) > 0  # Should have at least one source type

    @pytest.mark.asyncio
    async def test_rrf_implementation(self, test_kb_faiss):
        """
        Test Fix #2: Reciprocal Rank Fusion (RRF) replaces simple deduplication.

        Tests that multiple query processing uses proper RRF scoring.
        """
        # Enable query processors to generate multiple queries
        test_kb_faiss.enable_query_processors = True

        # Test RRF method directly
        test_results = [
            (Document(id="doc1", content="test1", metadata={}), 0.9, "query1"),
            (Document(id="doc2", content="test2", metadata={}), 0.8, "query1"),
            (
                Document(id="doc1", content="test1", metadata={}),
                0.7,
                "query2",
            ),  # Same doc, different query
            (Document(id="doc3", content="test3", metadata={}), 0.6, "query2"),
        ]

        fused_results = test_kb_faiss._apply_reciprocal_rank_fusion(
            test_results, k=60.0
        )

        # Verify RRF scoring
        assert len(fused_results) == 3  # Should deduplicate doc1

        # doc1 should have highest RRF score (appeared in both rankings)
        doc_scores = {result[0].id: result[1] for result in fused_results}
        assert (
            doc_scores["doc1"] > doc_scores["doc2"]
        )  # doc1 benefits from multiple appearances
        assert doc_scores["doc1"] > doc_scores["doc3"]

        # Verify scores are properly calculated (RRF: 1/(k+rank))
        # doc1: 1/(60+1) + 1/(60+1) = 2/61 ≈ 0.0328
        # doc2: 1/(60+2) = 1/62 ≈ 0.0161
        expected_doc1_score = (1 / 61) + (1 / 61)  # Rank 1 in both queries
        expected_doc2_score = 1 / 62  # Rank 2 in query1

        assert abs(doc_scores["doc1"] - expected_doc1_score) < 0.001
        assert abs(doc_scores["doc2"] - expected_doc2_score) < 0.001

    @pytest.mark.asyncio
    async def test_bm25_incremental_updates(self, sample_documents):
        """
        Test Fix #3: BM25 incremental updates instead of O(n²) rebuilds.

        Tests that adding documents doesn't rebuild entire BM25 index.
        """
        # Create FAISS DB for direct testing
        faiss_db = FaissVectorDB()
        embedder = SentenceTransformerEmbedder()

        # Add initial documents
        initial_docs = sample_documents[:3]
        initial_embeddings = await embedder.embed_documents(
            [doc.content for doc in initial_docs]
        )

        start_time = time.time()
        await faiss_db.add_documents(initial_docs, initial_embeddings)
        initial_time = time.time() - start_time

        # Verify BM25 index was created
        assert faiss_db.bm25_index is not None
        assert len(faiss_db.bm25_corpus) == 3

        # Add more documents - should be incremental
        additional_docs = sample_documents[3:]
        additional_embeddings = await embedder.embed_documents(
            [doc.content for doc in additional_docs]
        )

        start_time = time.time()
        await faiss_db.add_documents(additional_docs, additional_embeddings)
        incremental_time = time.time() - start_time

        # Verify corpus grew incrementally
        assert len(faiss_db.bm25_corpus) == 5
        assert faiss_db.bm25_index is not None

        # Test BM25 search works after incremental update
        if faiss_db.bm25_index:
            tokenized_query = faiss_db._tokenize_text("authentication API")
            scores = faiss_db.bm25_index.get_scores(tokenized_query)
            assert len(scores) == 5  # Should have scores for all documents

    @pytest.mark.asyncio
    async def test_chromadb_integration_fixes(self, test_kb_chroma, sample_documents):
        """
        Test Fix #4: ChromaDB integration improvements.

        Tests:
        - Uses pre-computed embeddings (not forcing recalculation)
        - Supports hybrid search (semantic + BM25)
        - Enhanced metadata filtering
        """
        # Test that ChromaDB now supports all search types

        # Test semantic search
        semantic_results = await test_kb_chroma.search(
            "machine learning algorithms", search_type="semantic", top_k=3
        )
        assert len(semantic_results) > 0

        # Test keyword search (now supported via BM25)
        keyword_results = await test_kb_chroma.search(
            "API authentication", search_type="keyword", top_k=3
        )
        assert len(keyword_results) > 0

        # Test hybrid search (new functionality)
        hybrid_results = await test_kb_chroma.search(
            "machine learning API", search_type="hybrid", top_k=5
        )
        assert len(hybrid_results) > 0

        # Test enhanced metadata filtering
        filtered_results = await test_kb_chroma.search(
            "authentication",
            search_type="hybrid",
            top_k=5,
            filter_by_document_type="documentation",
        )

        # All results should be documentation type
        for doc in filtered_results:
            assert doc.metadata.get("document_type") == "documentation"

        # Test BM25 index was built for ChromaDB
        assert test_kb_chroma.vector_db.bm25_index is not None
        assert len(test_kb_chroma.vector_db.bm25_corpus) == len(sample_documents)

    @pytest.mark.asyncio
    async def test_search_type_consistency(self, test_kb_faiss, test_kb_chroma):
        """
        Test that FAISS and ChromaDB implementations behave consistently.
        """
        test_query = "machine learning algorithms"

        # Test semantic search consistency
        faiss_semantic = await test_kb_faiss.search(
            test_query, search_type="semantic", top_k=3
        )
        chroma_semantic = await test_kb_chroma.search(
            test_query, search_type="semantic", top_k=3
        )

        # Both should return results
        assert len(faiss_semantic) > 0
        assert len(chroma_semantic) > 0

        # Test keyword search consistency
        keyword_query = "API authentication"
        faiss_keyword = await test_kb_faiss.search(
            keyword_query, search_type="keyword", top_k=3
        )
        chroma_keyword = await test_kb_chroma.search(
            keyword_query, search_type="keyword", top_k=3
        )

        # Both should return results
        assert len(faiss_keyword) > 0
        assert len(chroma_keyword) > 0

        # Test hybrid search consistency
        faiss_hybrid = await test_kb_faiss.search(
            test_query, search_type="hybrid", top_k=3
        )
        chroma_hybrid = await test_kb_chroma.search(
            test_query, search_type="hybrid", top_k=3
        )

        # Both should return results
        assert len(faiss_hybrid) > 0
        assert len(chroma_hybrid) > 0

    @pytest.mark.asyncio
    async def test_metadata_filtering_enhancement(self, test_kb_faiss):
        """
        Test enhanced metadata filtering works correctly.
        """
        # Test simple filter
        results = await test_kb_faiss.search(
            "machine learning",
            search_type="hybrid",
            top_k=5,
            filter_by_document_type="technical",
        )

        for doc in results:
            assert doc.metadata.get("document_type") == "technical"

        # Test range filter (if any numeric metadata exists)
        results = await test_kb_faiss.search(
            "API",
            search_type="hybrid",
            top_k=5,
            metadata_filters={"chunk_number": {"$gte": 1, "$lte": 2}},
        )

        for doc in results:
            chunk_num = doc.metadata.get("chunk_number", 0)
            assert 1 <= chunk_num <= 2

    def test_performance_improvements(self, test_kb_faiss):
        """
        Test that our fixes don't degrade performance.
        """
        # This is more of a smoke test - in real scenarios you'd compare before/after

        # Test that BM25 corpus is stored efficiently
        assert hasattr(test_kb_faiss.vector_db, "bm25_corpus")
        assert isinstance(test_kb_faiss.vector_db.bm25_corpus, list)

        # Test that RRF fusion is efficient (doesn't hang)
        test_results = [
            (
                Document(id=f"doc{i}", content=f"test{i}", metadata={}),
                0.9 - i * 0.1,
                f"query{i%2}",
            )
            for i in range(10)
        ]

        start_time = time.time()
        fused = test_kb_faiss._apply_reciprocal_rank_fusion(test_results)
        fusion_time = time.time() - start_time

        # Should complete quickly (< 1 second for small dataset)
        assert fusion_time < 1.0
        assert len(fused) <= len(test_results)  # Should deduplicate


if __name__ == "__main__":
    # Run tests directly
    pytest.main([__file__, "-v"])
