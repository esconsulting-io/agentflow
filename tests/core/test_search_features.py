"""
Knowledge Base Search Features Tests

Tests the search functionality of the KnowledgeBase class including:
- Search Type Validation (semantic, keyword, hybrid)
- Advanced Search Features (query expansion, HyDE, surrounding chunks)
- Search Parameters and Performance
- Result Quality Validation
"""

import pytest
import time
from typing import Dict
from framework.knowledge.knowledge_base import KnowledgeBase


async def measure_search_time(kb, query: str, search_type: str, **kwargs) -> tuple:
    """Helper function to measure search time and return results with duration."""
    start_time = time.time()
    results = await kb.search(query=query, search_type=search_type, **kwargs)
    duration = time.time() - start_time
    return results, duration


@pytest.mark.asyncio
async def test_search_type_validation(results, test_kbs: Dict[str, KnowledgeBase]):
    """Test Search Type Validation"""
    results.start_section("1. Search Type Validation")

    # Define test queries
    test_queries = {
        "semantic": [
            "machine learning algorithms",
            "artificial intelligence concepts",
            "learning from data patterns"
        ],
        "keyword": [
            "API authentication bearer",
            "error handling codes",
            "customer support email"
        ],
        "hybrid": [
            "machine learning API implementation",
            "authentication error handling",
            "customer support automation"
        ]
    }

    # Test semantic search behavior
    if "semantic" in test_kbs and test_kbs["semantic"]._initialized:
        try:
            kb_semantic = test_kbs["semantic"]
            for query in test_queries["semantic"]:
                search_results, duration = await measure_search_time(
                    kb_semantic, query, "semantic", top_k=3
                )

                assert isinstance(search_results, list)
                assert len(search_results) > 0, f"No results for semantic query: {query}"

                for doc in search_results:
                    assert hasattr(doc, 'content')
                    assert hasattr(doc, 'metadata')
                    assert len(doc.content) > 0

                results.record_search_time(f"semantic ({query[:20]}...)", duration)

            results.test_passed("Semantic search behavior")

        except Exception as e:
            results.test_failed("Semantic search behavior", str(e))
    else:
        results.test_failed("Semantic search behavior", "Semantic KB not available")

    # Test keyword search behavior
    if "keyword" in test_kbs and test_kbs["keyword"]._initialized:
        try:
            kb_keyword = test_kbs["keyword"]
            for query in test_queries["keyword"]:
                search_results, duration = await measure_search_time(
                    kb_keyword, query, "keyword", top_k=3
                )

                assert isinstance(search_results, list)

                for doc in search_results:
                    assert hasattr(doc, 'content')
                    assert hasattr(doc, 'metadata')
                    assert len(doc.content) > 0

                results.record_search_time(f"keyword ({query[:20]}...)", duration)

            results.test_passed("Keyword search behavior")

        except Exception as e:
            results.test_failed("Keyword search behavior", str(e))
    else:
        results.test_failed("Keyword search behavior", "Keyword KB not available")

    # Test hybrid search behavior
    if "hybrid" in test_kbs and test_kbs["hybrid"]._initialized:
        try:
            kb_hybrid = test_kbs["hybrid"]
            for query in test_queries["hybrid"]:
                search_results, duration = await measure_search_time(
                    kb_hybrid, query, "hybrid", top_k=4
                )

                assert isinstance(search_results, list)
                assert len(search_results) > 0, f"No results for hybrid query: {query}"

                for doc in search_results:
                    assert hasattr(doc, 'content')
                    assert hasattr(doc, 'metadata')
                    assert len(doc.content) > 0

                results.record_search_time(f"hybrid ({query[:20]}...)", duration)

            results.test_passed("Hybrid search behavior")

        except Exception as e:
            results.test_failed("Hybrid search behavior", str(e))
    else:
        results.test_failed("Hybrid search behavior", "Hybrid KB not available")

    # Test search type switching
    if "semantic" in test_kbs and test_kbs["semantic"]._initialized:
        try:
            kb = test_kbs["semantic"]
            query = "machine learning concepts"

            semantic_results = await kb.search(query, search_type="semantic", top_k=3)
            keyword_results = await kb.search(query, search_type="keyword", top_k=3)
            hybrid_results = await kb.search(query, search_type="hybrid", top_k=3)

            for result_set in [semantic_results, keyword_results, hybrid_results]:
                assert isinstance(result_set, list)

            results.test_passed("Search type switching")

        except Exception as e:
            results.test_failed("Search type switching", str(e))
    else:
        results.test_failed("Search type switching", "Semantic KB not available")


@pytest.mark.asyncio
async def test_advanced_search_features(results, test_kbs: Dict[str, KnowledgeBase]):
    """Test Advanced Search Features"""
    results.start_section("2. Advanced Search Features")

    test_kb = test_kbs.get("semantic") if "semantic" in test_kbs and test_kbs["semantic"]._initialized else None

    if test_kb:
        # Test query expansion
        try:
            base_query = "ML"

            results_normal = await test_kb.search(
                query=base_query,
                top_k=3,
                enable_query_expansion=False
            )

            results_expanded = await test_kb.search(
                query=base_query,
                top_k=3,
                enable_query_expansion=True
            )

            assert isinstance(results_normal, list)
            assert isinstance(results_expanded, list)

            results.test_passed("Query expansion")

        except Exception as e:
            results.test_failed("Query expansion", str(e))

        # Test HyDE
        try:
            query = "What is supervised learning?"

            results_normal = await test_kb.search(
                query=query,
                top_k=3,
                enable_hyde=False
            )

            results_hyde = await test_kb.search(
                query=query,
                top_k=3,
                enable_hyde=True
            )

            assert isinstance(results_normal, list)
            assert isinstance(results_hyde, list)

            results.test_passed("HyDE (Hypothetical Document Embeddings)")

        except Exception as e:
            results.test_failed("HyDE (Hypothetical Document Embeddings)", str(e))

        # Test surrounding chunks
        try:
            query = "machine learning"

            results_normal = await test_kb.search(
                query=query,
                top_k=2,
                enable_surrounding_chunks=False
            )

            results_surrounding = await test_kb.search(
                query=query,
                top_k=2,
                enable_surrounding_chunks=True,
                neighboring_chunks_count=1
            )

            assert isinstance(results_normal, list)
            assert isinstance(results_surrounding, list)

            results.test_passed("Surrounding chunks retrieval")

        except Exception as e:
            results.test_failed("Surrounding chunks retrieval", str(e))

    else:
        results.test_failed("Advanced Search Features", "No test KB available")


@pytest.mark.asyncio
async def test_search_parameters_performance(results, test_kbs: Dict[str, KnowledgeBase]):
    """Test Search Parameters and Performance"""
    results.start_section("3. Search Parameters and Performance")

    test_kb = test_kbs.get("semantic") if "semantic" in test_kbs and test_kbs["semantic"]._initialized else None

    if test_kb:
        # Test top-k parameter validation
        try:
            query = "machine learning"

            for k in [1, 3, 5, 10]:
                search_results = await test_kb.search(query=query, top_k=k)
                assert isinstance(search_results, list)
                assert len(search_results) <= k, f"Got {len(search_results)} results when requesting {k}"

            results.test_passed("Top-k parameter validation")

        except Exception as e:
            results.test_failed("Top-k parameter validation", str(e))

        # Test similarity threshold
        try:
            query = "machine learning"

            thresholds = [0.0, 0.3, 0.6, 0.9]

            for threshold in thresholds:
                search_results = await test_kb.search(
                    query=query,
                    top_k=10,
                    similarity_threshold=threshold
                )
                assert isinstance(search_results, list)

            results.test_passed("Similarity threshold testing")

        except Exception as e:
            results.test_failed("Similarity threshold testing", str(e))

        # Test search consistency
        try:
            query = "API authentication"

            all_results = []
            for i in range(3):
                search_results = await test_kb.search(query=query, top_k=3)
                all_results.append(search_results)
                assert isinstance(search_results, list)

            results.test_passed("Search consistency")

        except Exception as e:
            results.test_failed("Search consistency", str(e))

        # Test performance measurement
        try:
            queries = [
                "machine learning",
                "API documentation",
                "customer support",
                "error handling",
                "authentication"
            ]

            total_duration = 0
            search_count = 0

            for query in queries:
                start_time = time.time()
                search_results = await test_kb.search(query=query, top_k=3)
                duration = time.time() - start_time

                assert isinstance(search_results, list)
                total_duration += duration
                search_count += 1
                results.record_search_time(f"perf ({query[:15]}...)", duration)

            avg_duration = total_duration / search_count if search_count > 0 else 0

            results.logger.info(f"   Average search time: {avg_duration:.3f}s")
            results.logger.info(f"   Total searches: {search_count}")

            results.test_passed("Performance measurement", avg_duration)

        except Exception as e:
            results.test_failed("Performance measurement", str(e))

    else:
        results.test_failed("Search Parameters and Performance", "No test KB available") 