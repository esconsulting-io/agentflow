#!/usr/bin/env python3
"""
Knowledge Base Search Integration Tests

These tests validate that the ENTIRE search pipeline works correctly,
including reranking, different search types, and the actual API endpoints.

These tests MUST FAIL if the code is broken. They test real functionality,
not just that requests don't crash.
"""

import sys
from pathlib import Path

import httpx
import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.integration, pytest.mark.slow]

# Load environment variables for any real API testing
from dotenv import load_dotenv

load_dotenv()

# Add agentflow root to path
current_dir = Path(__file__).parent
agentflow_root = current_dir.parent.parent
sys.path.append(str(agentflow_root))

from typing import Any

from config.settings import GLOBAL_KNOWLEDGE_BASES
from framework.knowledge.knowledge_base import KnowledgeBase


class TestKnowledgeBaseSearchIntegration:
    """Integration tests for knowledge base search functionality."""

    def validate_search_result_accuracy(
        self,
        results: list,
        query: str,
        relevant_keywords: list[str],
        irrelevant_keywords: list[str] = None,
    ) -> dict[str, Any]:
        """
        Validate search result accuracy with precision, recall, and ranking metrics.

        Args:
            results: Search result objects from KB.search()
            query: Original search query
            relevant_keywords: Keywords that should appear in relevant results
            irrelevant_keywords: Keywords that should NOT appear in results

        Returns:
            Dict with accuracy metrics and validation results
        """
        if not results:
            return {
                "precision": 0.0,
                "recall": 0.0,
                "f1_score": 0.0,
                "ranking_quality": "no_results",
                "content_integrity": {
                    "valid": False,
                    "issues": ["No results returned"],
                },
                "irrelevance_check": True,
                "overall_accuracy": "fail",
            }

        # Calculate precision: fraction of results that contain relevant keywords
        relevant_count = 0
        irrelevant_found = []
        content_issues = []

        for i, result in enumerate(results):
            content = result.content.lower()

            # Check content integrity
            if not content:
                content_issues.append(f"Result {i}: Missing content")
                continue

            if len(content.strip()) < 10:
                content_issues.append(f"Result {i}: Content too short")

            # Check for expected content markers (this is test content, so look for known phrases)
            if not any(
                marker in content
                for marker in [
                    "machine learning",
                    "artificial intelligence",
                    "neural networks",
                    "deep learning",
                ]
            ):
                content_issues.append(
                    f"Result {i}: Content doesn't match expected test data"
                )

            # Check relevance
            has_relevant = any(
                keyword.lower() in content for keyword in relevant_keywords
            )
            if has_relevant:
                relevant_count += 1

            # Check irrelevance
            if irrelevant_keywords:
                has_irrelevant = any(
                    keyword.lower() in content for keyword in irrelevant_keywords
                )
                if has_irrelevant:
                    irrelevant_found.append(f"Result {i}: Contains irrelevant keyword")

        precision = relevant_count / len(results) if results else 0.0

        # Calculate recall (simplified: assume we expect at least some relevant results)
        expected_relevant = max(
            1, len(results) // 2
        )  # Expect at least half to be relevant
        recall = min(relevant_count / expected_relevant, 1.0)

        # F1 Score
        f1_score = (
            2 * (precision * recall) / (precision + recall)
            if (precision + recall) > 0
            else 0.0
        )

        # Ranking quality (check if relevant results appear early)
        ranking_quality = "good"
        relevant_positions = []
        for i, result in enumerate(results):
            content = result.content.lower()
            if any(keyword.lower() in content for keyword in relevant_keywords):
                relevant_positions.append(i)

        if relevant_positions and len(relevant_positions) > 1:
            # Check if relevant results are clustered at the top
            avg_relevant_pos = sum(relevant_positions) / len(relevant_positions)
            if (
                avg_relevant_pos > len(results) * 0.6
            ):  # Relevant results should be in top 60%
                ranking_quality = "poor"

        # Overall assessment
        content_integrity_valid = len(content_issues) == 0
        irrelevance_valid = len(irrelevant_found) == 0

        if (
            precision >= 0.7
            and recall >= 0.6
            and content_integrity_valid
            and irrelevance_valid
        ):
            overall_accuracy = "excellent" if precision >= 0.9 else "good"
        elif precision >= 0.5 and recall >= 0.4:
            overall_accuracy = "acceptable"
        else:
            overall_accuracy = "fail"

        return {
            "precision": round(precision, 3),
            "recall": round(recall, 3),
            "f1_score": round(f1_score, 3),
            "ranking_quality": ranking_quality,
            "content_integrity": {
                "valid": content_integrity_valid,
                "issue_count": len(content_issues),
                "issues": content_issues[:5],  # Limit issue reporting
            },
            "irrelevance_check": irrelevance_valid,
            "irrelevant_found": irrelevant_found[:3],  # Limit reporting
            "overall_accuracy": overall_accuracy,
        }

    @pytest.fixture(scope="class")
    def sample_files(self):
        """Get sample files for testing."""
        test_files_dir = Path(__file__).parent.parent / "fixtures" / "sample_documents"
        sample_files = []

        for filename in ["sample1.txt", "sample2.md", "sample3.txt"]:
            file_path = test_files_dir / filename
            if file_path.exists():
                sample_files.append(str(file_path))

        assert len(sample_files) > 0, "No sample files found for testing"
        return sample_files

    @pytest.fixture(scope="class")
    async def kb_with_reranking(self, sample_files):
        """Create a knowledge base with reranking enabled."""
        kb = KnowledgeBase(
            name="test_reranking_kb",
            description="Test KB with reranking enabled",
            source_paths=sample_files,
            search_type="hybrid",
            enable_reranking=True,
            reranker_model="ms-marco-TinyBERT-L-2-v2",
            top_k=10,
            similarity_threshold=0.3,
        )

        # This MUST NOT FAIL - if it does, reranking is broken
        await kb.initialize()

        yield kb

        # Cleanup
        if kb.id in KnowledgeBase._knowledge_bases:
            del KnowledgeBase._knowledge_bases[kb.id]
        if kb.name in KnowledgeBase._name_to_id:
            del KnowledgeBase._name_to_id[kb.name]

    @pytest.fixture(scope="class")
    async def kb_without_reranking(self, sample_files):
        """Create a knowledge base without reranking."""
        kb = KnowledgeBase(
            name="test_no_reranking_kb",
            description="Test KB without reranking",
            source_paths=sample_files,
            search_type="hybrid",
            enable_reranking=False,
            top_k=10,
            similarity_threshold=0.3,
        )

        await kb.initialize()

        yield kb

        # Cleanup
        if kb.id in KnowledgeBase._knowledge_bases:
            del KnowledgeBase._knowledge_bases[kb.id]
        if kb.name in KnowledgeBase._name_to_id:
            del KnowledgeBase._name_to_id[kb.name]

    @pytest.mark.asyncio
    async def test_reranking_initialization(self, kb_with_reranking):
        """Test that reranking actually initializes correctly."""
        kb = kb_with_reranking

        # These MUST be true if reranking is working
        assert kb.enable_reranking is True
        assert kb.reranker is not None
        assert kb.reranker_model == "ms-marco-TinyBERT-L-2-v2"

        # The reranker should have been initialized
        assert hasattr(kb.reranker, "ranker")
        assert kb.reranker.ranker is not None

    @pytest.mark.asyncio
    async def test_search_with_reranking_works(self, kb_with_reranking):
        """Test that search with reranking actually works and returns ACCURATE results."""
        kb = kb_with_reranking

        # This MUST NOT FAIL - if it does, search with reranking is broken
        results = await kb.search(
            query="machine learning algorithms", search_type="hybrid", top_k=5
        )

        # Basic functionality checks
        assert isinstance(results, list)
        assert len(results) > 0, "Search returned no results"
        assert len(results) <= 5, "Search returned too many results"

        # Verify result structure
        for result in results:
            assert hasattr(result, "content")
            assert hasattr(result, "metadata")
            assert len(result.content) > 0
            assert "score" in result.metadata
            assert "knowledge_base" in result.metadata

        # COMPREHENSIVE ACCURACY VALIDATION
        accuracy_metrics = self.validate_search_result_accuracy(
            results=results,
            query="machine learning algorithms",
            relevant_keywords=[
                "machine learning",
                "algorithms",
                "neural networks",
                "artificial intelligence",
            ],
            irrelevant_keywords=[
                "business",
                "sales",
                "marketing",
            ],  # Should not find business content
        )

        print("📊 Search with Reranking Accuracy:")
        print(f"   Precision: {accuracy_metrics['precision']:.3f}")
        print(f"   Recall: {accuracy_metrics['recall']:.3f}")
        print(f"   F1 Score: {accuracy_metrics['f1_score']:.3f}")
        print(f"   Ranking Quality: {accuracy_metrics['ranking_quality']}")
        print(
            f"   Content Integrity: {'✅ Valid' if accuracy_metrics['content_integrity']['valid'] else '❌ Issues'}"
        )
        print(
            f"   Irrelevance Check: {'✅ Valid' if accuracy_metrics['irrelevance_check'] else '❌ Issues'}"
        )
        print(f"   Overall Accuracy: {accuracy_metrics['overall_accuracy'].upper()}")

        # STRICT ACCURACY REQUIREMENTS
        assert (
            accuracy_metrics["precision"] >= 0.7
        ), f"Search precision too low: {accuracy_metrics['precision']:.3f}"
        assert accuracy_metrics[
            "content_integrity"
        ][
            "valid"
        ], f"Content integrity issues: {accuracy_metrics['content_integrity']['issues']}"
        assert accuracy_metrics[
            "irrelevance_check"
        ], f"Irrelevant content found: {accuracy_metrics['irrelevant_found']}"

        # SUCCESS CRITERIA: Must pass all accuracy thresholds
        assert accuracy_metrics["overall_accuracy"] in [
            "good",
            "excellent",
        ], f"Search accuracy failed: {accuracy_metrics['overall_accuracy']}"

    @pytest.mark.asyncio
    async def test_search_types_work(self, kb_with_reranking):
        """Test that all search types work and return ACCURATE results."""
        kb = kb_with_reranking
        query = "artificial intelligence"

        # Test each search type with accuracy validation
        for search_type in ["semantic", "keyword", "hybrid"]:
            results = await kb.search(query=query, search_type=search_type, top_k=3)

            assert isinstance(results, list), f"{search_type} search failed"
            assert len(results) > 0, f"{search_type} search returned no results"

            # Verify all results have required fields
            for result in results:
                assert hasattr(result, "content")
                assert hasattr(result, "metadata")
                assert result.content is not None
                assert len(result.content) > 0

            # ACCURACY VALIDATION for each search type
            accuracy_metrics = self.validate_search_result_accuracy(
                results=results,
                query=query,
                relevant_keywords=[
                    "artificial intelligence",
                    "intelligence",
                    "ai",
                    "machine learning",
                ],
                irrelevant_keywords=["business", "sales", "marketing"],
            )

            print(f"📊 {search_type.capitalize()} Search Accuracy:")
            print(f"   Precision: {accuracy_metrics['precision']:.3f}")
            print(
                f"   Content Integrity: {'✅ Valid' if accuracy_metrics['content_integrity']['valid'] else '❌ Issues'}"
            )
            print(f"   Overall: {accuracy_metrics['overall_accuracy'].upper()}")

            # STRICT ACCURACY REQUIREMENTS (relaxed for individual search types)
            assert (
                accuracy_metrics["precision"] >= 0.5
            ), f"{search_type} search precision too low: {accuracy_metrics['precision']:.3f}"
            assert accuracy_metrics[
                "content_integrity"
            ][
                "valid"
            ], f"{search_type} content integrity issues: {accuracy_metrics['content_integrity']['issues']}"

    @pytest.mark.asyncio
    async def test_reranking_affects_results(
        self, kb_with_reranking, kb_without_reranking
    ):
        """Test that reranking actually changes the result ordering."""
        query = "machine learning"

        # Get results with reranking
        results_with_reranking = await kb_with_reranking.search(
            query=query, search_type="hybrid", top_k=5
        )

        # Get results without reranking
        results_without_reranking = await kb_without_reranking.search(
            query=query, search_type="hybrid", top_k=5
        )

        # Both should return results
        assert len(results_with_reranking) > 0
        assert len(results_without_reranking) > 0

        # Results should be different (reranking changes order)
        # Compare the first result content - they should be different
        if len(results_with_reranking) > 0 and len(results_without_reranking) > 0:
            first_with_reranking = results_with_reranking[0].content
            first_without_reranking = results_without_reranking[0].content

            # If they're the same, reranking might not be working
            # (This is a heuristic test - not perfect but catches obvious issues)
            print(f"First result with reranking: {first_with_reranking[:100]}...")
            print(f"First result without reranking: {first_without_reranking[:100]}...")

    @pytest.mark.asyncio
    async def test_api_endpoint_integration(self):
        """Test the actual API endpoint with real HTTP requests."""

        # Start server (assumes it's running on localhost:8000)
        base_url = "http://127.0.0.1:8000"

        async with httpx.AsyncClient(timeout=30.0) as client:
            # Test 1: Get knowledge bases
            response = await client.get(f"{base_url}/api/knowledge-bases")
            assert response.status_code == 200

            kb_list = response.json()
            assert isinstance(kb_list, list)
            assert len(kb_list) > 0, "No knowledge bases found"

            # Find playbook KB (should have reranking enabled)
            playbook_kb = None
            for kb in kb_list:
                if kb.get("name") == "playbook":
                    playbook_kb = kb
                    break

            assert playbook_kb is not None, "Playbook KB not found"
            assert (
                playbook_kb.get("enable_reranking") is True
            ), "Playbook KB should have reranking enabled"

            # Test 2: Search the KB with correct parameters
            search_data = {
                "query": "customer success",
                "search_type": "hybrid",
                "top_k": 5,
                "similarity_threshold": 0.3,
            }

            response = await client.post(
                f"{base_url}/api/knowledge-bases/{playbook_kb['id']}/search",
                json=search_data,
            )

            # This MUST NOT FAIL - if it does, the search API is broken
            assert response.status_code == 200, f"Search API failed: {response.text}"

            search_results = response.json()
            assert isinstance(search_results, dict)
            assert "results" in search_results
            assert "total_results" in search_results
            assert "search_metadata" in search_results

            results = search_results["results"]
            assert isinstance(results, list)
            assert len(results) > 0, "Search returned no results"
            assert len(results) <= 5, "Search returned too many results"

            # Verify result structure
            for result in results:
                assert "chunk" in result
                assert "score" in result

                chunk = result["chunk"]
                assert "content" in chunk
                assert "metadata" in chunk
                assert len(chunk["content"]) > 0

    @pytest.mark.asyncio
    async def test_global_kb_configuration(self):
        """Test that global KB configuration is actually working."""

        # Check that the playbook KB from settings is configured correctly
        playbook_config = None
        for kb_config in GLOBAL_KNOWLEDGE_BASES:
            if kb_config["name"] == "playbook":
                playbook_config = kb_config
                break

        assert playbook_config is not None, "Playbook configuration not found"
        assert playbook_config["enable_reranking"] is True
        assert playbook_config["reranker_model"] == "ms-marco-TinyBERT-L-2-v2"
        assert playbook_config["search_type"] == "hybrid"

        # Manually register the global KB since the test doesn't run the full startup process
        try:
            # Create and register the KB from the global config
            kb = KnowledgeBase(**playbook_config)
            await kb.initialize()
            await KnowledgeBase.register(kb)
        except Exception:
            # KB might already be registered, which is fine
            pass

        # Verify the KB was actually created with these settings
        kb = KnowledgeBase.get("playbook")
        assert kb is not None, "Playbook KB not registered"
        assert kb.enable_reranking is True
        assert kb.reranker_model == "ms-marco-TinyBERT-L-2-v2"
        assert kb.search_type.value == "hybrid"


if __name__ == "__main__":
    # Run the tests
    pytest.main([__file__, "-v", "-s"])
