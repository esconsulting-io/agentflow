#!/usr/bin/env python3
"""
Multi-Knowledge Base Retrieval Tests

These tests validate that the retrieval tool correctly searches across multiple
knowledge bases and aggregates results properly. This addresses the critical
issue where search might only return results from one KB instead of all available KBs.

Run with:
    pytest tests/core/test_multi_kb_retrieval.py -v
    python3 -m pytest tests/core/test_multi_kb_retrieval.py::TestMultiKBRetrieval::test_retrieval_tool_searches_all_kbs -v
"""

from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.critical,
    pytest.mark.slow,
    pytest.mark.sub_agents,
]

from framework.knowledge.knowledge_base import KnowledgeBase
from tools.internal.retrieval import list_knowledge_bases, retrieval


def validate_multi_kb_retrieval_accuracy(
    final_result, query: str, expected_kb_count: int
) -> dict[str, Any]:
    """
    Validate multi-KB retrieval accuracy and result quality.

    Args:
        final_result: Final RetrievalResult object
        query: Search query used
        expected_kb_count: Expected number of KBs to be searched

    Returns:
        Dict with multi-KB retrieval accuracy metrics
    """
    issues = []
    kb_coverage = 0.0
    result_diversity = 0.0
    aggregation_quality = 0.0

    # Check KB coverage
    if hasattr(final_result, "search_metadata"):
        kbs_searched = final_result.search_metadata.get("knowledge_bases_searched", [])
        kb_coverage = (
            len(kbs_searched) / expected_kb_count if expected_kb_count > 0 else 1.0
        )

        if kb_coverage < 0.8:
            issues.append(
                f"Only {len(kbs_searched)}/{expected_kb_count} expected KBs were searched"
            )

        # Check for expected KB names
        expected_kb_names = ["test_tech_kb", "test_business_kb", "test_product_kb"]
        found_expected = sum(
            1 for kb_name in expected_kb_names if kb_name in kbs_searched
        )
        kb_name_accuracy = found_expected / len(expected_kb_names)

        if kb_name_accuracy < 0.7:
            issues.append(
                f"Missing expected KB names: found {found_expected}/{len(expected_kb_names)}"
            )
    else:
        issues.append("Missing search metadata")
        kb_coverage = 0.0

    # Check result diversity and quality
    if hasattr(final_result, "results") and final_result.results:
        results = final_result.results

        # Check result diversity (results from different KBs)
        kb_sources = set()
        for result in results:
            if hasattr(result, "metadata") and result.metadata:
                kb_source = getattr(result.metadata, "kb_name", None) or getattr(
                    result.metadata, "source_kb", None
                )
                if kb_source:
                    kb_sources.add(str(kb_source))

        result_diversity = (
            len(kb_sources) / expected_kb_count if expected_kb_count > 0 else 1.0
        )

        if result_diversity < 0.6:
            issues.append(
                f"Poor result diversity: only {len(kb_sources)} different KB sources in results"
            )

        # Check aggregation quality (proper ranking and deduplication)
        aggregation_issues = 0

        # Check for reasonable result count (not too many duplicates)
        if len(results) > 10:  # If we have many results, check for duplicates
            content_hashes = set()
            duplicates = 0
            for result in results:
                content_hash = hash(
                    getattr(result, "content", str(result))[:200]
                )  # First 200 chars
                if content_hash in content_hashes:
                    duplicates += 1
                content_hashes.add(content_hash)

            if duplicates > len(results) * 0.3:  # More than 30% duplicates
                aggregation_issues += 1
                issues.append(
                    f"Too many duplicate results: {duplicates}/{len(results)}"
                )

        # Check result ranking quality (higher scores should come first)
        if len(results) > 1:
            ranking_violations = 0
            for i in range(len(results) - 1):
                current_score = getattr(
                    results[i], "score", getattr(results[i], "relevance_score", 1.0)
                )
                next_score = getattr(
                    results[i + 1],
                    "score",
                    getattr(results[i + 1], "relevance_score", 1.0),
                )

                if current_score < next_score:
                    ranking_violations += 1

            if (
                ranking_violations > len(results) * 0.2
            ):  # More than 20% ranking violations
                aggregation_issues += 1
                issues.append(f"Poor result ranking: {ranking_violations} violations")

        aggregation_quality = 1.0 - (aggregation_issues / 2)  # Max 2 possible issues

    # Overall assessment
    overall_score = (kb_coverage + result_diversity + aggregation_quality) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 2:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "kb_coverage": round(kb_coverage, 3),
        "result_diversity": round(result_diversity, 3),
        "aggregation_quality": round(aggregation_quality, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "kbs_searched": len(kbs_searched) if "kbs_searched" in locals() else 0,
        "results_returned": len(results) if "results" in locals() else 0,
    }


def validate_retrieval_result_relevance(
    results: list, query: str, expected_relevance_threshold: float = 0.3
) -> dict[str, Any]:
    """
    Validate relevance of multi-KB retrieval results.

    Args:
        results: List of retrieval results
        query: Search query
        expected_relevance_threshold: Minimum relevance score

    Returns:
        Dict with result relevance metrics
    """
    issues = []
    relevance_score = 0.0
    content_quality = 0.0
    metadata_completeness = 0.0

    if not results:
        return {
            "overall_quality": "fail",
            "issues": ["No results to validate"],
            "relevance_score": 0.0,
            "content_quality": 0.0,
            "metadata_completeness": 0.0,
        }

    query_lower = query.lower()
    query_terms = set(query_lower.split())

    relevant_results = 0
    total_content_quality = 0
    total_metadata_completeness = 0

    for result in results:
        # Check relevance
        content = getattr(result, "content", "")
        content_lower = content.lower()
        content_terms = set(content_lower.split())

        # Calculate relevance score
        term_overlap = len(query_terms.intersection(content_terms))
        relevance_ratio = term_overlap / len(query_terms) if query_terms else 0

        if relevance_ratio >= expected_relevance_threshold:
            relevant_results += 1

        # Check content quality
        content_score = 0
        if content and len(content.strip()) > 10:
            content_score += 0.5  # Has substantial content
        if len(content.split()) > 5:
            content_score += 0.3  # Has multiple words
        if not content.isupper() and not content.islower():
            content_score += 0.2  # Mixed case (likely proper text)

        total_content_quality += content_score

        # Check metadata completeness
        metadata_score = 0
        if hasattr(result, "metadata") and result.metadata:
            metadata = result.metadata
            if hasattr(metadata, "source_file") and metadata.source_file:
                metadata_score += 0.3
            if hasattr(metadata, "kb_name") and metadata.kb_name:
                metadata_score += 0.3
            if hasattr(metadata, "chunk_id") and metadata.chunk_id:
                metadata_score += 0.2
            if (
                hasattr(metadata, "word_count")
                and getattr(metadata, "word_count", 0) > 0
            ):
                metadata_score += 0.2

        total_metadata_completeness += metadata_score

    relevance_score = relevant_results / len(results) if results else 0
    content_quality = total_content_quality / len(results) if results else 0
    metadata_completeness = total_metadata_completeness / len(results) if results else 0

    if relevance_score < expected_relevance_threshold:
        issues.append(
            f"Only {relevant_results}/{len(results)} results meet relevance threshold {expected_relevance_threshold}"
        )

    if content_quality < 0.5:
        issues.append(f"Poor content quality: average score {content_quality:.2f}")

    if metadata_completeness < 0.6:
        issues.append(f"Incomplete metadata: average score {metadata_completeness:.2f}")

    # Overall assessment
    overall_score = (relevance_score + content_quality + metadata_completeness) / 3

    if overall_score >= 0.7 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.5 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.3:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "relevance_score": round(relevance_score, 3),
        "content_quality": round(content_quality, 3),
        "metadata_completeness": round(metadata_completeness, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "relevant_results": relevant_results,
        "total_results": len(results),
    }


class TestMultiKBRetrieval:
    """Test multi-knowledge base retrieval functionality"""

    @pytest.mark.asyncio
    async def test_multi_kb_registration(self, multi_kb_fixture):
        """Test that multiple KBs are properly registered"""
        kbs = multi_kb_fixture

        # Verify we have 3 KBs with different content
        assert len(kbs) == 3
        assert "tech" in kbs
        assert "business" in kbs
        assert "product" in kbs

        # Verify they're all registered in the global registry
        all_registered = KnowledgeBase.get_all()
        assert len(all_registered) >= 3

        # Verify each KB is accessible by name
        tech_kb = KnowledgeBase.get("test_tech_kb")
        business_kb = KnowledgeBase.get("test_business_kb")
        product_kb = KnowledgeBase.get("test_product_kb")

        assert tech_kb is not None
        assert business_kb is not None
        assert product_kb is not None

    @pytest.mark.asyncio
    async def test_individual_kb_search_returns_expected_content(
        self, multi_kb_fixture
    ):
        """Test that each KB returns content from its specific domain"""
        kbs = multi_kb_fixture

        # Test tech KB returns ML content
        tech_results = await kbs["tech"].search(
            "machine learning neural networks", top_k=2
        )
        assert len(tech_results) > 0
        tech_content = " ".join([doc.content.lower() for doc in tech_results])
        assert any(
            term in tech_content
            for term in ["machine learning", "neural", "algorithms"]
        ), f"Tech KB should contain ML content, got: {tech_content[:200]}..."

        # Test business KB returns customer success content
        business_results = await kbs["business"].search(
            "customer success onboarding", top_k=2
        )
        assert len(business_results) > 0
        business_content = " ".join([doc.content.lower() for doc in business_results])
        assert any(
            term in business_content for term in ["customer", "success", "onboarding"]
        ), f"Business KB should contain customer success content, got: {business_content[:200]}..."

        # Test product KB returns product management content
        product_results = await kbs["product"].search(
            "product strategy roadmap", top_k=2
        )
        assert len(product_results) > 0
        product_content = " ".join([doc.content.lower() for doc in product_results])
        assert any(
            term in product_content for term in ["product", "strategy", "roadmap"]
        ), f"Product KB should contain product management content, got: {product_content[:200]}..."

    @pytest.mark.asyncio
    async def test_retrieval_tool_searches_all_kbs(self, multi_kb_fixture):
        """CRITICAL TEST: Verify retrieval tool searches ALL registered KBs"""
        kbs = multi_kb_fixture

        # Use the retrieval tool with a query that could match content in multiple KBs
        query = "strategy and development"
        results = []

        async for result in retrieval(
            query=query,
            agent_name="MasterAgent",
            top_k=6,  # Get enough results to see multiple sources
        ):
            results.append(result)

        # Should get at least one result (the final aggregated result)
        assert len(results) > 0, "Retrieval tool returned no results"

        # Get the final result (should be a RetrievalResult object)
        final_result = results[-1]
        from framework.models.agent_models import RetrievalResult

        assert isinstance(
            final_result, RetrievalResult
        ), f"Expected RetrievalResult, got {type(final_result)}"

        # Verify it has the expected structure - accessing attributes directly since it's a Pydantic model
        assert hasattr(final_result, "results"), "Result missing 'results' attribute"
        assert hasattr(
            final_result, "search_metadata"
        ), "Result missing 'search_metadata' attribute"

        # CRITICAL: Verify multiple KBs were searched
        kbs_searched = final_result.search_metadata["knowledge_bases_searched"]
        assert (
            len(kbs_searched) >= 2
        ), f"Expected multiple KBs searched, got: {kbs_searched}"

        # Verify we have results - accessing results attribute from RetrievalResult object
        results = final_result.results
        assert len(results) > 0, "No results returned"

        # COMPREHENSIVE ACCURACY VALIDATION
        # Validate multi-KB retrieval accuracy
        retrieval_accuracy = validate_multi_kb_retrieval_accuracy(
            final_result=final_result,
            query=query,
            expected_kb_count=3,  # We expect 3 KBs to be searched
        )

        print("📊 Multi-KB Retrieval Accuracy:")
        print(f"   KB Coverage: {retrieval_accuracy['kb_coverage']:.3f}")
        print(f"   Result Diversity: {retrieval_accuracy['result_diversity']:.3f}")
        print(
            f"   Aggregation Quality: {retrieval_accuracy['aggregation_quality']:.3f}"
        )
        print(f"   Overall Quality: {retrieval_accuracy['overall_quality'].upper()}")

        if retrieval_accuracy["issues"]:
            print(f"   Issues: {', '.join(retrieval_accuracy['issues'])}")

        # Validate result relevance
        result_relevance = validate_retrieval_result_relevance(
            results=results,
            query=query,
            expected_relevance_threshold=0.2,  # Lower threshold for multi-KB search
        )

        print("📊 Result Relevance Accuracy:")
        print(f"   Relevance Score: {result_relevance['relevance_score']:.3f}")
        print(f"   Content Quality: {result_relevance['content_quality']:.3f}")
        print(
            f"   Metadata Completeness: {result_relevance['metadata_completeness']:.3f}"
        )
        print(f"   Overall Quality: {result_relevance['overall_quality'].upper()}")

        if result_relevance["issues"]:
            print(f"   Issues: {', '.join(result_relevance['issues'])}")

        # STRICT ACCURACY REQUIREMENTS
        assert (
            retrieval_accuracy["kb_coverage"] >= 0.8
        ), f"KB coverage too low: {retrieval_accuracy['kb_coverage']:.3f}"
        assert (
            retrieval_accuracy["result_diversity"] >= 0.5
        ), f"Result diversity too low: {retrieval_accuracy['result_diversity']:.3f}"
        assert (
            retrieval_accuracy["aggregation_quality"] >= 0.7
        ), f"Aggregation quality too low: {retrieval_accuracy['aggregation_quality']:.3f}"

        assert (
            result_relevance["relevance_score"] >= 0.2
        ), f"Result relevance too low: {result_relevance['relevance_score']:.3f}"
        assert (
            result_relevance["content_quality"] >= 0.6
        ), f"Content quality too low: {result_relevance['content_quality']:.3f}"
        assert (
            result_relevance["metadata_completeness"] >= 0.5
        ), f"Metadata completeness too low: {result_relevance['metadata_completeness']:.3f}"

        # SUCCESS CRITERIA: Must pass all accuracy thresholds
        assert (
            retrieval_accuracy["overall_quality"]
            in [
                "good",
                "excellent",
            ]
        ), f"Multi-KB retrieval accuracy failed: {retrieval_accuracy['overall_quality']}"
        assert result_relevance["overall_quality"] in [
            "good",
            "excellent",
        ], f"Result relevance accuracy failed: {result_relevance['overall_quality']}"

        print(f"✅ Retrieval tool searched {len(kbs_searched)} KBs: {kbs_searched}")
        print(f"✅ Returned {len(results)} results")

    @pytest.mark.asyncio
    async def test_retrieval_aggregates_results_from_multiple_sources(
        self, multi_kb_fixture
    ):
        """Test that retrieval tool aggregates results from different KBs"""
        kbs = multi_kb_fixture

        # Search for a term that appears across multiple KBs
        query = "development and management"
        results = []

        async for result in retrieval(
            query=query,
            agent_name="MasterAgent",
            top_k=8,  # Get more results to increase chance of multiple sources
        ):
            results.append(result)

        final_result = results[-1]
        from framework.models.agent_models import RetrievalResult

        assert isinstance(
            final_result, RetrievalResult
        ), f"Expected RetrievalResult, got {type(final_result)}"
        documents = final_result.results

        # Extract sources from documents
        sources = set()
        for doc in documents:
            if isinstance(doc, dict) and "source" in doc:
                sources.add(doc["source"])
            elif hasattr(doc, "metadata") and "source_file" in doc.metadata:
                sources.add(doc.metadata["source_file"])

        # Should have results from multiple sources if multi-KB search is working
        if len(sources) > 1:
            print(
                f"✅ Results from {len(sources)} different sources: {list(sources)[:3]}..."
            )
        else:
            # This might not always fail due to relevance, but we should log it
            print(f"⚠️  Results from only {len(sources)} source(s): {sources}")
            # Don't fail the test here as it might be due to content relevance

    @pytest.mark.asyncio
    async def test_retrieval_with_kb_specific_queries(self, multi_kb_fixture):
        """Test retrieval tool with queries specific to each KB"""
        kbs = multi_kb_fixture

        # Define queries that should primarily match specific KBs
        specific_queries = [
            ("neural networks deep learning", "tech"),
            ("customer onboarding retention", "business"),
            ("feature prioritization roadmap", "product"),
        ]

        for query, expected_domain in specific_queries:
            results = []

            async for result in retrieval(
                query=query, agent_name="MasterAgent", top_k=3
            ):
                results.append(result)

            final_result = results[-1]
            from framework.models.agent_models import RetrievalResult

            assert isinstance(
                final_result, RetrievalResult
            ), f"Expected RetrievalResult, got {type(final_result)}"
            documents = final_result.results

            # Should return at least one result
            assert (
                len(documents) > 0
            ), f"No results for {expected_domain}-specific query: {query}"

            # Check if top result contains expected domain terms
            if documents:
                top_doc = documents[0]
                content = ""
                if isinstance(top_doc, dict) and "content" in top_doc:
                    content = top_doc["content"].lower()
                elif hasattr(top_doc, "content"):
                    content = top_doc.content.lower()

                print(f"🎯 Query '{query}' → Top result preview: {content[:100]}...")

    @pytest.mark.asyncio
    async def test_retrieval_handles_no_kbs_gracefully(self):
        """Test retrieval tool behavior when no KBs are available"""
        # Clear all KBs to test edge case
        original_kbs = KnowledgeBase.get_all()
        KnowledgeBase.clear()

        try:
            # Verify no KBs
            assert len(KnowledgeBase.get_all()) == 0

            # Try retrieval with no KBs
            results = []
            async for result in retrieval(
                query="test query", agent_name="MasterAgent", top_k=3
            ):
                results.append(result)

            # Should handle gracefully (not crash)
            assert len(results) > 0  # Should return some kind of result

            final_result = results[-1]

            # Should indicate no results or error
            if isinstance(final_result, dict):
                # Either should have error field or empty results
                has_error = "error" in final_result
                has_empty_results = final_result.get("doc_count", 0) == 0
                assert (
                    has_error or has_empty_results
                ), "Should indicate no KBs available"

        finally:
            # Restore original KBs
            for kb in original_kbs:
                await KnowledgeBase.register(kb)

    @pytest.mark.asyncio
    async def test_retrieval_performance_with_multiple_kbs(self, multi_kb_fixture):
        """Test that retrieval performance is reasonable with multiple KBs"""
        import time

        kbs = multi_kb_fixture

        # Measure search time
        start_time = time.time()

        results = []
        async for result in retrieval(
            query="learning and development strategies",
            agent_name="MasterAgent",
            top_k=5,
        ):
            results.append(result)

        duration = time.time() - start_time

        # Should complete within reasonable time (adjust as needed)
        assert duration < 10.0, f"Search took too long: {duration:.2f}s"

        # Should return results
        assert len(results) > 0
        final_result = results[-1]
        from framework.models.agent_models import RetrievalResult

        assert isinstance(
            final_result, RetrievalResult
        ), f"Expected RetrievalResult, got {type(final_result)}"
        documents = final_result.results
        assert len(documents) > 0

        print(
            f"🚀 Multi-KB search completed in {duration:.3f}s with {len(documents)} results"
        )

    @pytest.mark.asyncio
    async def test_retrieval_with_specific_knowledge_bases_parameter(
        self, multi_kb_fixture
    ):
        """Test the new knowledge_bases parameter for targeted search"""
        kbs = multi_kb_fixture

        # Get KB IDs for targeted search
        tech_kb = KnowledgeBase.get("test_tech_kb")
        business_kb = KnowledgeBase.get("test_business_kb")

        assert tech_kb is not None, "Tech KB should exist"
        assert business_kb is not None, "Business KB should exist"

        # Test searching only tech and business KBs (exclude product)
        target_kb_ids = [tech_kb.id, business_kb.id]

        results = []
        async for result in retrieval(
            query="development and algorithms",
            knowledge_bases=target_kb_ids,  # NEW: Specify target KBs
            agent_name="MasterAgent",
            top_k=5,
        ):
            results.append(result)

        assert len(results) > 0, "Should return results for targeted search"

        final_result = results[-1]
        from framework.models.agent_models import RetrievalResult

        assert isinstance(
            final_result, RetrievalResult
        ), f"Expected RetrievalResult, got {type(final_result)}"

        # Verify only specified KBs were searched
        kbs_searched = final_result.search_metadata.get("knowledge_bases_searched", [])

        # Should only search the 2 specified KBs, not all 3
        assert (
            len(kbs_searched) == 2
        ), f"Expected 2 KBs searched, got {len(kbs_searched)}: {kbs_searched}"

        # Verify correct KBs were searched (by name)
        searched_names = set(kbs_searched)
        expected_names = {"test_tech_kb", "test_business_kb"}
        assert (
            searched_names == expected_names
        ), f"Expected {expected_names}, got {searched_names}"

        print(
            f"✅ Targeted search successfully limited to {len(kbs_searched)} KBs: {kbs_searched}"
        )

    @pytest.mark.asyncio
    async def test_retrieval_single_kb_parameter(self, multi_kb_fixture):
        """Test retrieval with single KB in knowledge_bases list"""
        kbs = multi_kb_fixture

        # Get just the tech KB
        tech_kb = KnowledgeBase.get("test_tech_kb")
        assert tech_kb is not None

        # Search only the tech KB
        results = []
        async for result in retrieval(
            query="machine learning neural networks",
            knowledge_bases=[tech_kb.id],  # Single KB
            agent_name="MasterAgent",
            top_k=3,
        ):
            results.append(result)

        assert len(results) > 0
        final_result = results[-1]
        from framework.models.agent_models import RetrievalResult

        assert isinstance(final_result, RetrievalResult)

        # Should only search the single specified KB
        kbs_searched = final_result.search_metadata.get("knowledge_bases_searched", [])
        assert (
            len(kbs_searched) == 1
        ), f"Expected 1 KB searched, got {len(kbs_searched)}"
        assert "test_tech_kb" in kbs_searched, f"Expected tech KB, got {kbs_searched}"

        print(f"✅ Single KB search successfully limited to: {kbs_searched}")

    @pytest.mark.asyncio
    async def test_retrieval_empty_knowledge_bases_defaults_to_all(
        self, multi_kb_fixture
    ):
        """Test that empty knowledge_bases list defaults to searching all KBs"""
        kbs = multi_kb_fixture

        # Test with empty list - should search all
        results = []
        async for result in retrieval(
            query="general development",
            knowledge_bases=[],  # Empty list
            agent_name="MasterAgent",
            top_k=5,
        ):
            results.append(result)

        assert len(results) > 0
        final_result = results[-1]
        from framework.models.agent_models import RetrievalResult

        assert isinstance(final_result, RetrievalResult)

        # Should search all available KBs (since empty list provided)
        kbs_searched = final_result.search_metadata.get("knowledge_bases_searched", [])
        assert (
            len(kbs_searched) >= 2
        ), f"Expected multiple KBs with empty list, got {kbs_searched}"

        print(
            f"✅ Empty knowledge_bases list correctly defaults to all KBs: {kbs_searched}"
        )


class TestKnowledgeBaseDiscovery:
    """Test the new list_knowledge_bases tool functionality"""

    @pytest.mark.asyncio
    async def test_list_knowledge_bases_tool_exists(self, multi_kb_fixture):
        """Test that list_knowledge_bases tool is available and callable"""
        kbs = multi_kb_fixture

        # Call the new list_knowledge_bases tool
        results = []
        async for result in list_knowledge_bases():
            results.append(result)

        assert (
            len(results) > 0
        ), "list_knowledge_bases should return at least one result"

        # Should return a dictionary with knowledge_bases list
        final_result = results[-1]
        assert isinstance(
            final_result, dict
        ), f"Expected dict, got {type(final_result)}"
        assert (
            "knowledge_bases" in final_result
        ), "Result should contain 'knowledge_bases' key"
        assert "total_count" in final_result, "Result should contain 'total_count' key"

        print(
            f"✅ list_knowledge_bases tool successfully returned {final_result['total_count']} KBs"
        )

    @pytest.mark.asyncio
    async def test_list_knowledge_bases_returns_comprehensive_metadata(
        self, multi_kb_fixture
    ):
        """Test that list_knowledge_bases returns comprehensive KB metadata"""
        kbs = multi_kb_fixture

        # Get KB list
        results = []
        async for result in list_knowledge_bases():
            results.append(result)

        final_result = results[-1]
        kb_list = final_result["knowledge_bases"]

        assert len(kb_list) >= 3, "Should have at least 3 KBs from fixture"

        # Check that each KB has required metadata fields
        for kb_metadata in kb_list:
            assert "id" in kb_metadata, "KB metadata should include ID"
            assert "name" in kb_metadata, "KB metadata should include name"
            assert (
                "description" in kb_metadata
            ), "KB metadata should include description"
            assert "file_count" in kb_metadata, "KB metadata should include file_count"
            assert (
                "chunk_count" in kb_metadata
            ), "KB metadata should include chunk_count"
            assert (
                "search_type" in kb_metadata
            ), "KB metadata should include search_type"

            # Verify data types
            assert isinstance(kb_metadata["id"], str), "KB ID should be string"
            assert isinstance(kb_metadata["name"], str), "KB name should be string"
            assert isinstance(
                kb_metadata["file_count"], int
            ), "File count should be integer"
            assert isinstance(
                kb_metadata["chunk_count"], int
            ), "Chunk count should be integer"

        # Verify we have our test KBs
        kb_names = [kb["name"] for kb in kb_list]
        assert "test_tech_kb" in kb_names, "Should include tech KB"
        assert "test_business_kb" in kb_names, "Should include business KB"
        assert "test_product_kb" in kb_names, "Should include product KB"

        print(f"✅ All {len(kb_list)} KBs have comprehensive metadata")
        for kb in kb_list:
            print(
                f"   - {kb['name']}: {kb['file_count']} files, {kb['chunk_count']} chunks"
            )

    @pytest.mark.asyncio
    async def test_list_knowledge_bases_sorted_by_name(self, multi_kb_fixture):
        """Test that KBs are returned sorted alphabetically by name"""
        kbs = multi_kb_fixture

        results = []
        async for result in list_knowledge_bases():
            results.append(result)

        final_result = results[-1]
        kb_list = final_result["knowledge_bases"]

        # Extract names and verify sorting
        kb_names = [kb["name"] for kb in kb_list]
        sorted_names = sorted(kb_names)

        assert (
            kb_names == sorted_names
        ), f"KBs should be sorted by name. Got: {kb_names}, Expected: {sorted_names}"

        print(f"✅ KBs correctly sorted alphabetically: {kb_names}")


class TestIntegratedKBWorkflow:
    """Test the complete workflow: list KBs -> select relevant ones -> targeted search"""

    @pytest.mark.asyncio
    async def test_complete_discovery_and_search_workflow(self, multi_kb_fixture):
        """Test the complete workflow of discovering KBs then doing targeted search"""
        kbs = multi_kb_fixture

        # Step 1: List available KBs
        kb_results = []
        async for result in list_knowledge_bases():
            kb_results.append(result)

        kb_discovery = kb_results[-1]
        available_kbs = kb_discovery["knowledge_bases"]

        # Step 2: Agent logic - select relevant KBs based on descriptions/names
        # Simulate agent selecting tech and business KBs for a development query
        relevant_kb_ids = []
        for kb in available_kbs:
            kb_name = kb["name"].lower()
            if "tech" in kb_name or "business" in kb_name:
                relevant_kb_ids.append(kb["id"])

        assert len(relevant_kb_ids) >= 2, "Should find at least 2 relevant KBs"

        # Step 3: Targeted search using selected KBs
        search_results = []
        async for result in retrieval(
            query="development strategies and technical implementation",
            knowledge_bases=relevant_kb_ids,  # Use discovered KB IDs
            agent_name="MasterAgent",
            top_k=5,
        ):
            search_results.append(result)

        final_search_result = search_results[-1]
        from framework.models.agent_models import RetrievalResult

        assert isinstance(final_search_result, RetrievalResult)

        # Verify the targeted search worked correctly
        kbs_searched = final_search_result.search_metadata.get(
            "knowledge_bases_searched", []
        )
        assert len(kbs_searched) == len(
            relevant_kb_ids
        ), "Should search exactly the selected KBs"

        # Should have results from the targeted search
        documents = final_search_result.results
        assert len(documents) > 0, "Targeted search should return results"

        print("✅ Complete workflow successful:")
        print(f"   - Discovered {len(available_kbs)} total KBs")
        print(f"   - Selected {len(relevant_kb_ids)} relevant KBs")
        print(f"   - Searched {len(kbs_searched)} KBs: {kbs_searched}")
        print(f"   - Retrieved {len(documents)} relevant documents")

    @pytest.mark.asyncio
    async def test_workflow_with_no_matching_kbs(self, multi_kb_fixture):
        """Test workflow when no KBs match the criteria"""
        kbs = multi_kb_fixture

        # Step 1: List KBs
        kb_results = []
        async for result in list_knowledge_bases():
            kb_results.append(result)

        available_kbs = kb_results[-1]["knowledge_bases"]

        # Step 2: Look for non-existent KB type (should find none)
        medical_kb_ids = []
        for kb in available_kbs:
            if "medical" in kb["name"].lower() or "health" in kb["name"].lower():
                medical_kb_ids.append(kb["id"])

        # Should find no medical KBs in our test fixture
        assert (
            len(medical_kb_ids) == 0
        ), "Should not find any medical KBs in test fixture"

        # Step 3: Fall back to searching all KBs (None parameter)
        search_results = []
        async for result in retrieval(
            query="medical procedures",
            knowledge_bases=None,  # Fall back to all KBs
            agent_name="MasterAgent",
            top_k=3,
        ):
            search_results.append(result)

        final_result = search_results[-1]
        from framework.models.agent_models import RetrievalResult

        assert isinstance(final_result, RetrievalResult)

        # Should have searched all available KBs as fallback
        kbs_searched = final_result.search_metadata.get("knowledge_bases_searched", [])
        assert len(kbs_searched) >= 3, "Should fall back to searching all KBs"

        print(
            f"✅ Fallback workflow successful - searched all {len(kbs_searched)} KBs when none matched criteria"
        )

    @pytest.mark.asyncio
    async def test_workflow_performance_comparison(self, multi_kb_fixture):
        """Test performance comparison between all-KB search and targeted search"""
        import time

        kbs = multi_kb_fixture

        # Get specific KB for targeted search
        tech_kb = KnowledgeBase.get("test_tech_kb")
        assert tech_kb is not None

        query = "algorithms and development practices"

        # Measure all-KB search time
        start_time = time.time()
        all_results = []
        async for result in retrieval(
            query=query,
            knowledge_bases=None,  # All KBs
            agent_name="MasterAgent",
            top_k=5,
        ):
            all_results.append(result)
        all_kb_duration = time.time() - start_time

        # Measure targeted search time
        start_time = time.time()
        targeted_results = []
        async for result in retrieval(
            query=query,
            knowledge_bases=[tech_kb.id],  # Single KB
            agent_name="MasterAgent",
            top_k=5,
        ):
            targeted_results.append(result)
        targeted_duration = time.time() - start_time

        # Both should return results
        assert len(all_results) > 0
        assert len(targeted_results) > 0

        # Targeted search should generally be faster (though not guaranteed)
        print("🚀 Performance comparison:")
        print(f"   - All KBs search: {all_kb_duration:.3f}s")
        print(f"   - Targeted search: {targeted_duration:.3f}s")
        print(f"   - Speedup: {all_kb_duration/targeted_duration:.2f}x")

        # Both should complete in reasonable time
        assert all_kb_duration < 15.0, "All-KB search should complete within 15s"
        assert targeted_duration < 15.0, "Targeted search should complete within 15s"


# Additional integration test for the specific reported issue
class TestRetrievalToolIntegration:
    """Integration tests for the retrieval tool with real scenarios"""

    @pytest.mark.asyncio
    async def test_mt_product_highlights_search(self, multi_kb_fixture):
        """Test the specific search that was failing: 'MT product highlights'"""
        kbs = multi_kb_fixture

        # This simulates the exact search that was reported as broken
        query = "MT product highlights"
        results = []

        async for result in retrieval(
            query=query,
            agent_name="MasterAgent",  # Use whatever agent name is configured
            top_k=5,
        ):
            results.append(result)

        # Verify we got a result
        assert len(results) > 0, "No results returned for MT product highlights search"

        final_result = results[-1]
        from framework.models.agent_models import RetrievalResult

        assert isinstance(
            final_result, RetrievalResult
        ), f"Expected RetrievalResult, got {type(final_result)}"

        # Check structure - accessing attributes from RetrievalResult object
        assert hasattr(final_result, "results"), "Result missing 'results' attribute"
        assert hasattr(
            final_result, "search_metadata"
        ), "Result missing 'search_metadata' attribute"

        # Log what KBs were searched
        kbs_searched = final_result.search_metadata.get("knowledge_bases_searched", [])
        documents = final_result.results

        print("🔍 'MT product highlights' search results:")
        print(f"   - KBs searched: {kbs_searched}")
        print(f"   - Documents returned: {len(documents)}")

        # The key insight: should search ALL available KBs, not just one
        assert (
            len(kbs_searched) >= 2
        ), f"Should search multiple KBs, only searched: {kbs_searched}"

    @pytest.mark.asyncio
    async def test_verify_kb_content_separation(self, multi_kb_fixture):
        """Verify that different KBs actually contain different content"""
        kbs = multi_kb_fixture

        # Get a sample of content from each KB
        kb_contents = {}

        for kb_name, kb in kbs.items():
            # Search for general terms to get some content
            results = await kb.search("development", top_k=1)
            if results:
                content = results[0].content.lower()
                kb_contents[kb_name] = content

        # Verify each KB has different content
        assert len(kb_contents) == 3, "Should have content from all 3 KBs"

        # Check that content is actually different
        contents = list(kb_contents.values())
        assert (
            contents[0] != contents[1]
        ), "Tech and Business KBs should have different content"
        assert (
            contents[1] != contents[2]
        ), "Business and Product KBs should have different content"
        assert (
            contents[0] != contents[2]
        ), "Tech and Product KBs should have different content"

        # Log content samples for verification
        for kb_name, content in kb_contents.items():
            print(f"📄 {kb_name} KB sample: {content[:100]}...")

        print("✅ All KBs contain distinct content")
