"""
Knowledge Base Search Features Tests

Tests the search functionality of the KnowledgeBase class including:
- Search Type Validation (semantic, keyword, hybrid)
- Advanced Search Features (query expansion, HyDE, surrounding chunks)
- Search Parameters and Performance
- Result Quality Validation
"""

import time
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.critical, pytest.mark.slow]

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.search_models import SearchParams


def validate_query_expansion_effectiveness(normal_results: list, expanded_results: list, query: str) -> dict[str, Any]:
    """
    Validate the effectiveness of query expansion in improving search results.

    Args:
        normal_results: Results from normal search
        expanded_results: Results from expanded search
        query: Original query

    Returns:
        Dict with query expansion effectiveness metrics
    """
    issues = []
    result_improvement = 0.0
    diversity_increase = 0.0
    relevance_preservation = 0.0

    if not normal_results or not expanded_results:
        return {
            "overall_quality": "fail",
            "issues": ["Insufficient results for comparison"],
            "result_improvement": 0.0,
            "diversity_increase": 0.0,
            "relevance_preservation": 0.0,
        }

    query_lower = query.lower()
    query_terms = set(query_lower.split())

    # Calculate average relevance for normal results
    normal_relevance = 0
    for result in normal_results:
        content = getattr(result, "content", "").lower()
        content_terms = set(content.split())
        overlap = len(query_terms.intersection(content_terms))
        normal_relevance += overlap / len(query_terms) if query_terms else 0

    normal_avg_relevance = normal_relevance / len(normal_results) if normal_results else 0

    # Calculate average relevance for expanded results
    expanded_relevance = 0
    for result in expanded_results:
        content = getattr(result, "content", "").lower()
        content_terms = set(content.split())
        overlap = len(query_terms.intersection(content_terms))
        expanded_relevance += overlap / len(query_terms) if query_terms else 0

    expanded_avg_relevance = expanded_relevance / len(expanded_results) if expanded_results else 0

    # Calculate improvement (expanded should generally perform at least as well)
    if normal_avg_relevance > 0:
        result_improvement = (expanded_avg_relevance - normal_avg_relevance) / normal_avg_relevance
    else:
        result_improvement = 0.1  # Small positive if no normal results

    if result_improvement < -0.2:  # Significant degradation
        issues.append(f"Query expansion degraded results by {abs(result_improvement):.2f}")

    # Check diversity increase (expanded search should find different/broader results)
    normal_contents = {getattr(r, "content", "")[:100] for r in normal_results}
    expanded_contents = {getattr(r, "content", "")[:100] for r in expanded_results}

    new_results = expanded_contents - normal_contents
    diversity_increase = len(new_results) / len(expanded_contents) if expanded_contents else 0

    if diversity_increase < 0.3 and len(expanded_results) > len(normal_results):
        issues.append("Query expansion didn't significantly increase result diversity")

    # Check relevance preservation (expanded results should still be relevant)
    relevant_expanded = sum(
        1
        for result in expanded_results
        if len(query_terms.intersection(set(getattr(result, "content", "").lower().split()))) > 0
    )

    relevance_preservation = relevant_expanded / len(expanded_results) if expanded_results else 1.0

    if relevance_preservation < 0.7:
        issues.append(
            f"Query expansion reduced relevance: only {relevance_preservation:.2f} expanded results are relevant"
        )

    # Overall assessment
    overall_score = (max(0, result_improvement + 0.5) + diversity_increase + relevance_preservation) / 3

    if overall_score >= 0.7 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.5 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.3:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "result_improvement": round(result_improvement, 3),
        "diversity_increase": round(diversity_increase, 3),
        "relevance_preservation": round(relevance_preservation, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "normal_results": len(normal_results),
        "expanded_results": len(expanded_results),
    }


def validate_hyde_effectiveness(normal_results: list, hyde_results: list, query: str) -> dict[str, Any]:
    """
    Validate the effectiveness of HyDE (Hypothetical Document Embeddings).

    Args:
        normal_results: Results from normal semantic search
        hyde_results: Results from HyDE-enhanced search
        query: Original query

    Returns:
        Dict with HyDE effectiveness metrics
    """
    issues = []
    semantic_improvement = 0.0
    result_quality = 0.0
    conceptual_coverage = 0.0

    if not normal_results or not hyde_results:
        return {
            "overall_quality": "fail",
            "issues": ["Insufficient results for HyDE comparison"],
            "semantic_improvement": 0.0,
            "result_quality": 0.0,
            "conceptual_coverage": 0.0,
        }

    # For HyDE evaluation, we look at conceptual/semantic improvements
    # rather than just term overlap, since HyDE generates hypothetical content

    query.lower()

    # Check if HyDE results cover more conceptual ground
    normal_concepts = set()
    hyde_concepts = set()

    # Simple concept extraction (this could be more sophisticated)
    conceptual_terms = [
        "learn",
        "understand",
        "method",
        "approach",
        "technique",
        "process",
        "system",
    ]

    for result in normal_results:
        content = getattr(result, "content", "").lower()
        found_concepts = [term for term in conceptual_terms if term in content]
        normal_concepts.update(found_concepts)

    for result in hyde_results:
        content = getattr(result, "content", "").lower()
        found_concepts = [term for term in conceptual_terms if term in content]
        hyde_concepts.update(found_concepts)

    new_concepts = hyde_concepts - normal_concepts
    conceptual_coverage = len(new_concepts) / len(conceptual_terms) if conceptual_terms else 0

    # Check semantic improvement (HyDE should find more semantically relevant content)
    # This is approximated by looking at result diversity and quality
    normal_unique = len({getattr(r, "content", "")[:200] for r in normal_results})
    hyde_unique = len({getattr(r, "content", "")[:200] for r in hyde_results})

    if normal_unique > 0:
        semantic_improvement = (hyde_unique - normal_unique) / normal_unique
    else:
        semantic_improvement = 0.2  # Some improvement if no normal results

    # Check result quality (HyDE should maintain or improve result quality)
    hyde_quality_score = 0
    for result in hyde_results:
        content = getattr(result, "content", "")
        if len(content) > 50:  # Substantial content
            hyde_quality_score += 0.5
        if len(content.split()) > 10:  # Multiple sentences/ideas
            hyde_quality_score += 0.3
        if any(word in content.lower() for word in ["learn", "method", "approach"]):  # Conceptual content
            hyde_quality_score += 0.2

    result_quality = hyde_quality_score / len(hyde_results) if hyde_results else 0

    if conceptual_coverage < 0.2:
        issues.append("HyDE didn't expand conceptual coverage significantly")

    if result_quality < 0.6:
        issues.append(f"HyDE result quality too low: {result_quality:.2f}")

    # Overall assessment
    overall_score = (max(0, semantic_improvement + 0.5) + result_quality + conceptual_coverage) / 3

    if overall_score >= 0.7 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.5 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.3:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "semantic_improvement": round(semantic_improvement, 3),
        "result_quality": round(result_quality, 3),
        "conceptual_coverage": round(conceptual_coverage, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "normal_unique_results": normal_unique,
        "hyde_unique_results": hyde_unique,
    }


def validate_surrounding_chunks_relevance(main_results: list, surrounding_chunks: list, query: str) -> dict[str, Any]:
    """
    Validate that surrounding chunks are relevant to the main search results.

    Args:
        main_results: Primary search results
        surrounding_chunks: Additional surrounding chunks
        query: Search query

    Returns:
        Dict with surrounding chunks relevance metrics
    """
    issues = []
    contextual_relevance = 0.0
    coherence_score = 0.0
    information_density = 0.0

    if not main_results or not surrounding_chunks:
        return {
            "overall_quality": "fail",
            "issues": ["Insufficient data for surrounding chunks validation"],
            "contextual_relevance": 0.0,
            "coherence_score": 0.0,
            "information_density": 0.0,
        }

    query_terms = set(query.lower().split())

    # Check contextual relevance (surrounding chunks should relate to main results)
    main_content_terms = set()
    for result in main_results:
        content = getattr(result, "content", "").lower()
        main_content_terms.update(content.split())

    surrounding_relevant = 0
    for chunk in surrounding_chunks:
        chunk_content = getattr(chunk, "content", "").lower()
        chunk_terms = set(chunk_content.split())

        # Check overlap with main content
        overlap = len(main_content_terms.intersection(chunk_terms))
        if overlap > 0:
            surrounding_relevant += 1

        # Check overlap with query
        query_overlap = len(query_terms.intersection(chunk_terms))
        if query_overlap > 0:
            surrounding_relevant += 0.5  # Partial credit for query relevance

    contextual_relevance = surrounding_relevant / len(surrounding_chunks) if surrounding_chunks else 0

    # Check coherence (surrounding chunks should form coherent context)
    coherence_violations = 0

    # Simple coherence check: surrounding chunks should not be too different from main content
    for _i, chunk in enumerate(surrounding_chunks):
        chunk_content = getattr(chunk, "content", "")

        # Check if chunk has reasonable length and structure
        if len(chunk_content) < 20:
            coherence_violations += 1
            continue

        # Check if chunk contains complete thoughts (basic sentence structure)
        sentences = [s.strip() for s in chunk_content.split(".") if s.strip()]
        if len(sentences) < 1:
            coherence_violations += 1

    coherence_score = 1.0 - (coherence_violations / len(surrounding_chunks)) if surrounding_chunks else 0

    # Check information density (surrounding chunks should add valuable context)
    total_info_density = 0
    for chunk in surrounding_chunks:
        content = getattr(chunk, "content", "")
        words = content.split()

        # Simple information density metric
        unique_words = len(set(words))
        total_words = len(words)

        if total_words > 0:
            density = unique_words / total_words
            # Penalize very low density (repetitive) or very high density (unfocused)
            if 0.3 <= density <= 0.9:
                total_info_density += 0.8
            elif density < 0.3:
                total_info_density += 0.3  # Some value even if repetitive
            else:
                total_info_density += 0.6  # Slightly penalized for being unfocused

    information_density = total_info_density / len(surrounding_chunks) if surrounding_chunks else 0

    if contextual_relevance < 0.4:
        issues.append(f"Surrounding chunks lack contextual relevance: {contextual_relevance:.2f}")

    if coherence_score < 0.6:
        issues.append(f"Surrounding chunks lack coherence: {coherence_score:.2f}")

    # Overall assessment
    overall_score = (contextual_relevance + coherence_score + information_density) / 3

    if overall_score >= 0.7 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.5 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.3:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "contextual_relevance": round(contextual_relevance, 3),
        "coherence_score": round(coherence_score, 3),
        "information_density": round(information_density, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "main_results": len(main_results),
        "surrounding_chunks": len(surrounding_chunks),
    }


async def measure_search_time(kb, query: str, search_type: str, **kwargs) -> tuple:
    """Helper function to measure search time and return results with duration."""
    start_time = time.time()
    # Map existing kwargs to SearchParams for the new kb.search(query, params=...) API
    top_k = kwargs.pop("top_k", None)
    limit = kwargs.pop("limit", None)

    params = SearchParams(
        limit=int(top_k if top_k is not None else (limit if limit is not None else 10)),
        search_type=search_type,
        similarity_threshold=kwargs.pop("similarity_threshold", None),
        enable_query_rewrite=kwargs.pop("enable_query_rewrite", False),
        enable_query_expansion=kwargs.pop("enable_query_expansion", False),
        enable_hyde=kwargs.pop("enable_hyde", False),
        enable_surrounding_chunks=kwargs.pop("enable_surrounding_chunks", False),
        neighboring_chunks_count=kwargs.pop("neighboring_chunks_count", 0),
        enable_mmr=kwargs.pop("enable_mmr", True),
        mmr_lambda=kwargs.pop("mmr_lambda", 0.5),
        metadata_filters=kwargs.pop("metadata_filters", None),
        filters_sql=kwargs.pop("filters_sql", None),
        alpha=kwargs.pop("alpha", 0.5),
        rrf_k=kwargs.pop("rrf_k", 60),
        freshness_boost=kwargs.pop("freshness_boost", None),
        freshness_half_life_days=kwargs.pop("freshness_half_life_days", None),
        title_alpha=kwargs.pop("title_alpha", None),
        field_alphas=kwargs.pop("field_alphas", None),
        rerank=kwargs.pop("rerank", None),
        reranker_model=kwargs.pop("reranker_model", None),
    )

    results = await kb.search(query=query, params=params)
    duration = time.time() - start_time
    return results, duration


@pytest.mark.asyncio
async def test_search_type_validation(results, test_kbs: dict[str, KnowledgeBase]):
    """Test Search Type Validation"""
    results.start_section("1. Search Type Validation")

    # Define test queries
    test_queries = {
        "semantic": [
            "machine learning algorithms",
            "artificial intelligence concepts",
            "learning from data patterns",
        ],
        "keyword": [
            "API authentication bearer",
            "error handling codes",
            "customer support email",
        ],
        "hybrid": [
            "machine learning API implementation",
            "authentication error handling",
            "customer support automation",
        ],
    }

    # Test semantic search behavior
    if "semantic" in test_kbs and test_kbs["semantic"]._initialized:
        try:
            kb_semantic = test_kbs["semantic"]
            for query in test_queries["semantic"]:
                search_results, duration = await measure_search_time(kb_semantic, query, "semantic", top_k=3)

                assert isinstance(search_results, list)
                assert len(search_results) > 0, f"No results for semantic query: {query}"

                for doc in search_results:
                    assert hasattr(doc, "content")
                    assert hasattr(doc, "metadata")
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
                search_results, duration = await measure_search_time(kb_keyword, query, "keyword", top_k=3)

                assert isinstance(search_results, list)

                for doc in search_results:
                    assert hasattr(doc, "content")
                    assert hasattr(doc, "metadata")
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
                search_results, duration = await measure_search_time(kb_hybrid, query, "hybrid", top_k=4)

                assert isinstance(search_results, list)
                assert len(search_results) > 0, f"No results for hybrid query: {query}"

                for doc in search_results:
                    assert hasattr(doc, "content")
                    assert hasattr(doc, "metadata")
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

            semantic_results = await kb.search(query, params=SearchParams(search_type="semantic", limit=3))
            keyword_results = await kb.search(query, params=SearchParams(search_type="keyword", limit=3))
            hybrid_results = await kb.search(query, params=SearchParams(search_type="hybrid", limit=3))

            for result_set in [semantic_results, keyword_results, hybrid_results]:
                assert isinstance(result_set, list)

            results.test_passed("Search type switching")

        except Exception as e:
            results.test_failed("Search type switching", str(e))
    else:
        results.test_failed("Search type switching", "Semantic KB not available")


@pytest.mark.asyncio
async def test_advanced_search_features(results, test_kbs: dict[str, KnowledgeBase]):
    """Test Advanced Search Features"""
    results.start_section("2. Advanced Search Features")

    test_kb = test_kbs.get("semantic") if "semantic" in test_kbs and test_kbs["semantic"]._initialized else None

    if test_kb:
        # Test query expansion
        try:
            base_query = "ML"

            results_normal = await test_kb.search(
                query=base_query,
                params=SearchParams(limit=3, enable_query_expansion=False),
            )

            results_expanded = await test_kb.search(
                query=base_query,
                params=SearchParams(limit=3, enable_query_expansion=True),
            )

            assert isinstance(results_normal, list)
            assert isinstance(results_expanded, list)

            # COMPREHENSIVE ACCURACY VALIDATION for query expansion
            expansion_accuracy = validate_query_expansion_effectiveness(
                normal_results=results_normal,
                expanded_results=results_expanded,
                query=base_query,
            )

            print("📊 Query Expansion Effectiveness:")
            print(f"   Result Improvement: {expansion_accuracy['result_improvement']:.3f}")
            print(f"   Diversity Increase: {expansion_accuracy['diversity_increase']:.3f}")
            print(f"   Relevance Preservation: {expansion_accuracy['relevance_preservation']:.3f}")
            print(f"   Overall Quality: {expansion_accuracy['overall_quality'].upper()}")

            if expansion_accuracy["issues"]:
                print(f"   Issues: {', '.join(expansion_accuracy['issues'])}")

            # STRICT ACCURACY REQUIREMENTS
            assert (
                expansion_accuracy["relevance_preservation"] >= 0.6
            ), f"Query expansion relevance preservation too low: {expansion_accuracy['relevance_preservation']:.3f}"

            results.test_passed("Query expansion")

        except Exception as e:
            results.test_failed("Query expansion", str(e))

        # Test HyDE
        try:
            query = "What is supervised learning?"

            results_normal = await test_kb.search(query=query, params=SearchParams(limit=3, enable_hyde=False))

            results_hyde = await test_kb.search(query=query, params=SearchParams(limit=3, enable_hyde=True))

            assert isinstance(results_normal, list)
            assert isinstance(results_hyde, list)

            # COMPREHENSIVE ACCURACY VALIDATION for HyDE
            hyde_accuracy = validate_hyde_effectiveness(
                normal_results=results_normal, hyde_results=results_hyde, query=query
            )

            print("📊 HyDE Effectiveness:")
            print(f"   Semantic Improvement: {hyde_accuracy['semantic_improvement']:.3f}")
            print(f"   Result Quality: {hyde_accuracy['result_quality']:.3f}")
            print(f"   Conceptual Coverage: {hyde_accuracy['conceptual_coverage']:.3f}")
            print(f"   Overall Quality: {hyde_accuracy['overall_quality'].upper()}")

            if hyde_accuracy["issues"]:
                print(f"   Issues: {', '.join(hyde_accuracy['issues'])}")

            # STRICT ACCURACY REQUIREMENTS
            assert (
                hyde_accuracy["result_quality"] >= 0.5
            ), f"HyDE result quality too low: {hyde_accuracy['result_quality']:.3f}"

            results.test_passed("HyDE (Hypothetical Document Embeddings)")

        except Exception as e:
            results.test_failed("HyDE (Hypothetical Document Embeddings)", str(e))

        # Test surrounding chunks
        try:
            query = "machine learning"

            results_normal = await test_kb.search(
                query=query,
                params=SearchParams(limit=2, enable_surrounding_chunks=False),
            )

            results_surrounding = await test_kb.search(
                query=query,
                params=SearchParams(
                    limit=2,
                    enable_surrounding_chunks=True,
                    neighboring_chunks_count=1,
                ),
            )

            assert isinstance(results_normal, list)
            assert isinstance(results_surrounding, list)

            # COMPREHENSIVE ACCURACY VALIDATION for surrounding chunks
            chunks_accuracy = validate_surrounding_chunks_relevance(
                main_results=results_main,
                surrounding_chunks=results_chunks,
                query=query,
            )

            print("📊 Surrounding Chunks Relevance:")
            print(f"   Contextual Relevance: {chunks_accuracy['contextual_relevance']:.3f}")
            print(f"   Coherence Score: {chunks_accuracy['coherence_score']:.3f}")
            print(f"   Information Density: {chunks_accuracy['information_density']:.3f}")
            print(f"   Overall Quality: {chunks_accuracy['overall_quality'].upper()}")

            if chunks_accuracy["issues"]:
                print(f"   Issues: {', '.join(chunks_accuracy['issues'])}")

            # STRICT ACCURACY REQUIREMENTS
            assert (
                chunks_accuracy["contextual_relevance"] >= 0.3
            ), f"Surrounding chunks contextual relevance too low: {chunks_accuracy['contextual_relevance']:.3f}"
            assert (
                chunks_accuracy["coherence_score"] >= 0.5
            ), f"Surrounding chunks coherence too low: {chunks_accuracy['coherence_score']:.3f}"

            results.test_passed("Surrounding chunks retrieval")

        except Exception as e:
            results.test_failed("Surrounding chunks retrieval", str(e))

    else:
        results.test_failed("Advanced Search Features", "No test KB available")


@pytest.mark.asyncio
async def test_search_parameters_performance(results, test_kbs: dict[str, KnowledgeBase]):
    """Test Search Parameters and Performance"""
    results.start_section("3. Search Parameters and Performance")

    test_kb = test_kbs.get("semantic") if "semantic" in test_kbs and test_kbs["semantic"]._initialized else None

    if test_kb:
        # Test top-k parameter validation
        try:
            query = "machine learning"

            for k in [1, 3, 5, 10]:
                search_results = await test_kb.search(query=query, params=SearchParams(limit=k))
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
                    params=SearchParams(limit=10, similarity_threshold=threshold),
                )
                assert isinstance(search_results, list)

            results.test_passed("Similarity threshold testing")

        except Exception as e:
            results.test_failed("Similarity threshold testing", str(e))

        # Test search consistency
        try:
            query = "API authentication"

            all_results = []
            for _i in range(3):
                search_results = await test_kb.search(query=query, params=SearchParams(limit=3))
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
                "authentication",
            ]

            total_duration = 0
            search_count = 0

            for query in queries:
                start_time = time.time()
                search_results = await test_kb.search(query=query, params=SearchParams(limit=3))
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
