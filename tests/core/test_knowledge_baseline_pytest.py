#!/usr/bin/env python3
"""
Knowledge Framework Baseline Tests - Pytest Integration

Provides pytest-compatible tests that can be run as part of the regular test suite.
These tests establish baseline functionality and provide regression protection.

Run with:
    pytest tests/core/test_knowledge_baseline_pytest.py -v
    pytest tests/core/test_knowledge_baseline_pytest.py::test_knowledge_base_lifecycle -v
"""

import os
import tempfile

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.critical, pytest.mark.slow]

from framework.knowledge.knowledge_base import Document, KnowledgeBase


class TestKnowledgeBaseline:
    """Baseline tests for knowledge framework functionality."""

    @pytest.fixture(scope="function")
    async def temp_kb_files(self):
        """Create temporary test files for knowledge bases."""
        temp_dir = tempfile.mkdtemp(prefix="kb_test_")

        # Create sample content files
        tech_content = """
        Machine learning algorithms analyze data patterns to make predictions.
        Artificial intelligence encompasses various techniques including neural networks.
        Natural language processing enables computers to understand human language.
        Computer vision allows machines to interpret visual information from images.
        API authentication ensures secure access to application programming interfaces.
        """.strip()

        business_content = """
        Customer satisfaction drives business success through retention and referrals.
        Sales revenue growth requires effective marketing and customer outreach.
        Business development focuses on identifying opportunities and partnerships.
        Customer success ensures customers achieve desired outcomes with products.
        """.strip()

        tech_file = os.path.join(temp_dir, "tech.txt")
        business_file = os.path.join(temp_dir, "business.txt")

        with open(tech_file, "w", encoding="utf-8") as f:
            f.write(tech_content)
        with open(business_file, "w", encoding="utf-8") as f:
            f.write(business_content)

        yield {
            "temp_dir": temp_dir,
            "tech_file": tech_file,
            "business_file": business_file,
        }

        # Cleanup
        try:
            import shutil

            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass

    @pytest.fixture(scope="function")
    async def clean_kb_registry(self):
        """Ensure clean KB registry for each test."""
        # Clear any existing KBs
        KnowledgeBase.clear()
        yield
        # Cleanup after test
        KnowledgeBase.clear()

    @pytest.mark.asyncio
    async def test_knowledge_base_creation(self, temp_kb_files, clean_kb_registry):
        """Test basic knowledge base creation and initialization."""
        kb = KnowledgeBase(
            name="test_creation",
            description="Test KB creation",
            source_paths=[temp_kb_files["tech_file"]],
            search_type="hybrid",
            chunk_size=200,
        )

        # Verify properties
        assert kb.name == "test_creation"
        assert kb.description == "Test KB creation"
        assert kb.search_type.value == "hybrid"
        assert kb.chunk_size == 200
        assert len(kb.source_paths) == 1

        # Test initialization
        await kb.initialize()

        # Verify initialization
        stats = kb.get_stats()
        assert stats["total_chunks"] > 0, "KB should have chunks after initialization"
        assert stats["status"] in ["ready", "initialized"]

    @pytest.mark.asyncio
    async def test_search_types_functionality(self, temp_kb_files, clean_kb_registry):
        """Test all search types work correctly."""
        kb = KnowledgeBase(
            name="test_search_types",
            description="Test search types",
            source_paths=[temp_kb_files["tech_file"]],
            search_type="hybrid",
        )

        await kb.initialize()

        test_queries = [
            ("machine learning", "semantic"),
            ("artificial intelligence", "keyword"),
            ("neural networks", "hybrid"),
        ]

        for query, search_type in test_queries:
            results = await kb.search(query=query, search_type=search_type, top_k=3)

            assert (
                len(results) > 0
            ), f"No results for {search_type} search with query '{query}'"
            assert all(
                isinstance(r, Document) for r in results
            ), "All results should be Document instances"

            # Verify metadata
            for result in results:
                assert hasattr(result, "content"), "Result should have content"
                assert hasattr(result, "metadata"), "Result should have metadata"

    @pytest.mark.asyncio
    async def test_knowledge_base_registry_operations(
        self, temp_kb_files, clean_kb_registry
    ):
        """Test KB registry operations (register, lookup, list)."""
        # Create and register KBs
        tech_kb = KnowledgeBase(
            name="registry_tech",
            description="Tech KB",
            source_paths=[temp_kb_files["tech_file"]],
            tags=["tech"],
        )

        business_kb = KnowledgeBase(
            name="registry_business",
            description="Business KB",
            source_paths=[temp_kb_files["business_file"]],
            tags=["business"],
        )

        # Register without initialization for faster testing
        await KnowledgeBase.register(tech_kb, auto_initialize=False)
        await KnowledgeBase.register(business_kb, auto_initialize=False)

        # Test lookups
        assert KnowledgeBase.get_by_name("registry_tech") is tech_kb
        assert KnowledgeBase.get_by_name("registry_business") is business_kb
        assert KnowledgeBase.get_by_id(tech_kb.id) is tech_kb

        # Test listing
        all_kbs = KnowledgeBase.list()
        assert len(all_kbs) >= 2

        # Test filtering
        tech_kbs = KnowledgeBase.list(search_params={"tags": "tech"})
        assert len(tech_kbs) >= 1

        # Test count
        assert KnowledgeBase.count() >= 2

    @pytest.mark.asyncio
    async def test_metadata_enrichment(self, temp_kb_files, clean_kb_registry):
        """Test that search results have proper metadata enrichment."""
        kb = KnowledgeBase(
            name="test_metadata",
            description="Test metadata",
            source_paths=[temp_kb_files["tech_file"]],
            search_type="hybrid",
        )

        await kb.initialize()

        results = await kb.search(query="machine learning", top_k=2)

        for result in results:
            # Check for enriched metadata
            assert hasattr(result, "metadata"), "Result should have metadata"
            metadata = result.metadata

            # Should have search-related metadata in custom field
            assert hasattr(metadata, "custom"), "Metadata should have custom field"
            assert metadata.custom, "Custom field should not be empty"

            # Should have source information
            has_source_info = any(
                key in metadata.custom for key in ["source", "search_source"]
            )
            assert (
                has_source_info
            ), f"Missing source info in metadata: {metadata.custom}"

    @pytest.mark.asyncio
    async def test_error_handling_edge_cases(self, clean_kb_registry):
        """Test error handling for edge cases and invalid inputs."""
        # Test invalid KB creation
        with pytest.raises((ValueError, AssertionError)):
            KnowledgeBase(
                name="",
                description="Invalid KB",
                source_paths=[],  # Invalid empty name
            )

        # Test with valid KB for search error testing
        kb = KnowledgeBase(
            name="test_errors",
            description="Error testing KB",
            source_paths=["nonexistent_file.txt"],
        )

        # Should handle missing file gracefully during search
        with pytest.raises(Exception):
            await kb.initialize()

    @pytest.mark.asyncio
    @pytest.mark.performance
    async def test_search_performance_regression(
        self, temp_kb_files, clean_kb_registry
    ):
        """Test that searches complete within acceptable time limits."""
        kb = KnowledgeBase(
            name="test_performance",
            description="Performance test KB",
            source_paths=[temp_kb_files["tech_file"]],
            search_type="hybrid",
        )

        await kb.initialize()

        test_queries = [
            "machine learning",
            "artificial intelligence",
            "neural networks",
        ]
        max_time_per_search = 3.0  # 3 seconds max

        import time

        for query in test_queries:
            start_time = time.time()

            results = await kb.search(query=query, search_type="hybrid", top_k=3)

            search_time = time.time() - start_time

            assert (
                search_time < max_time_per_search
            ), f"Search too slow: {search_time:.2f}s for '{query}'"
            assert len(results) > 0, f"No results for query '{query}'"

    @pytest.mark.asyncio
    async def test_knowledge_base_stats_accuracy(
        self, temp_kb_files, clean_kb_registry
    ):
        """Test that KB statistics are accurate and informative."""
        kb = KnowledgeBase(
            name="test_stats",
            description="Stats test KB",
            source_paths=[temp_kb_files["tech_file"]],
            chunk_size=100,  # Smaller chunks for more predictable stats
        )

        await kb.initialize()

        stats = kb.get_stats()

        # Verify required stat fields
        required_fields = [
            "total_documents",
            "total_chunks",
            "status",
            "avg_chunk_size",
        ]
        for field in required_fields:
            assert field in stats, f"Missing required stat field: {field}"

        # Verify reasonable values
        assert stats["total_chunks"] > 0, "Should have chunks"
        assert stats["status"] in [
            "ready",
            "initialized",
        ], f"Unexpected status: {stats['status']}"
        assert stats["avg_chunk_size"] > 0, "Average chunk size should be positive"

    @pytest.mark.asyncio
    async def test_multiple_kb_isolation(self, temp_kb_files, clean_kb_registry):
        """Test that multiple KBs operate independently."""
        kb1 = KnowledgeBase(
            name="isolation_test_1",
            description="First KB",
            source_paths=[temp_kb_files["tech_file"]],
            search_type="semantic",
        )

        kb2 = KnowledgeBase(
            name="isolation_test_2",
            description="Second KB",
            source_paths=[temp_kb_files["business_file"]],
            search_type="keyword",
        )

        await kb1.initialize()
        await kb2.initialize()

        # Register both
        await KnowledgeBase.register(kb1, auto_initialize=False)
        await KnowledgeBase.register(kb2, auto_initialize=False)

        # Verify they maintain separate configurations
        assert kb1.search_type.value == "semantic"
        assert kb2.search_type.value == "keyword"
        assert kb1.name != kb2.name

        # Test independent searches
        results1 = await kb1.search("machine learning", top_k=2)
        results2 = await kb2.search("customer satisfaction", top_k=2)

        assert len(results1) > 0, "KB1 should return results"
        assert len(results2) > 0, "KB2 should return results"


# Integration with pytest's parametrized testing
@pytest.mark.parametrize("search_type", ["semantic", "keyword", "hybrid"])
@pytest.mark.asyncio
async def test_search_type_parametrized(search_type, temp_kb_files, clean_kb_registry):
    """Parametrized test for all search types."""
    kb = KnowledgeBase(
        name=f"test_{search_type}",
        description=f"Test {search_type} search",
        source_paths=[temp_kb_files["tech_file"]],
        search_type="hybrid",  # KB default, but we'll override in search
    )

    await kb.initialize()

    results = await kb.search(
        query="machine learning", search_type=search_type, top_k=2
    )

    assert len(results) > 0, f"{search_type} search should return results"
    assert all(
        isinstance(r, Document) for r in results
    ), "All results should be Documents"
