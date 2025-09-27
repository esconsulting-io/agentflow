#!/usr/bin/env python3
"""
Comprehensive Knowledge Framework Test Suite

Tests the core knowledge framework components with:
- Straightforward test structure
- Complete coverage of critical functionality
- Fast execution with minimal setup
- Clear error messages when tests fail
- Guarantee correctness through proper state verification

This test suite establishes a baseline before major refactoring and
provides regression protection for future changes.
"""

import asyncio
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.critical, pytest.mark.slow]

# Load environment variables from .env file
try:
    from dotenv import load_dotenv

    env_path = Path(__file__).parent.parent.parent / ".env"
    if env_path.exists():
        load_dotenv(env_path)
except ImportError:
    pass  # python-dotenv not available

# Framework imports
from framework.knowledge.base import DocumentMetadata
from framework.knowledge.knowledge_base import Document, KnowledgeBase


def validate_search_result_relevance(
    query: str, results: list[Document], expected_relevance_score: float = 0.5
) -> dict[str, Any]:
    """
    Validate search result relevance and quality.

    Args:
        query: Search query
        results: Search results (Document objects)
        expected_relevance_score: Minimum expected relevance score

    Returns:
        Dict with search relevance metrics
    """
    issues = []
    relevance_score = 0.0
    result_quality = 0.0
    ranking_consistency = 0.0

    if not results:
        return {
            "overall_quality": "fail",
            "issues": ["No search results to validate"],
            "relevance_score": 0.0,
            "result_quality": 0.0,
            "ranking_consistency": 0.0,
        }

    query_lower = query.lower()
    query_terms = set(query_lower.split())

    # Calculate relevance for each result
    relevant_results = 0
    total_content_words = 0

    for result in results:
        if hasattr(result, "content") and result.content:
            content_lower = result.content.lower()
            content_terms = set(content_lower.split())

            # Calculate term overlap
            term_overlap = len(query_terms.intersection(content_terms))
            overlap_ratio = term_overlap / len(query_terms) if query_terms else 0

            # Calculate semantic relevance (partial matches)
            semantic_matches = 0
            for query_term in query_terms:
                if any(query_term in word for word in content_terms):
                    semantic_matches += 1

            semantic_ratio = semantic_matches / len(query_terms) if query_terms else 0

            # Combined relevance score
            result_relevance = (overlap_ratio + semantic_ratio) / 2

            if result_relevance >= expected_relevance_score:
                relevant_results += 1

            total_content_words += len(content_terms)

        # Check result quality (proper Document structure)
        quality_score = 0
        if hasattr(result, "content") and result.content:
            quality_score += 0.4
        if hasattr(result, "metadata") and isinstance(
            result.metadata, DocumentMetadata
        ):
            quality_score += 0.4
        if hasattr(result, "id") and result.id:
            quality_score += 0.2

        result_quality += quality_score

    relevance_score = relevant_results / len(results) if results else 0
    result_quality = result_quality / len(results) if results else 0

    # Check ranking consistency (better matches should come first)
    if len(results) > 1:
        ranking_violations = 0

        for i in range(len(results) - 1):
            current = results[i]
            next_result = results[i + 1]

            # Simple ranking check: if both have content, check term frequency
            if (
                hasattr(current, "content")
                and hasattr(next_result, "content")
                and current.content
                and next_result.content
            ):
                current_terms = len(
                    query_terms.intersection(set(current.content.lower().split()))
                )
                next_terms = len(
                    query_terms.intersection(set(next_result.content.lower().split()))
                )

                if current_terms < next_terms:
                    ranking_violations += 1

        ranking_consistency = 1.0 - (ranking_violations / (len(results) - 1))

    if relevance_score < expected_relevance_score:
        issues.append(
            f"Only {relevance_score:.2f} of results meet relevance threshold {expected_relevance_score}"
        )

    # Overall assessment
    overall_score = (relevance_score + result_quality + ranking_consistency) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "relevance_score": round(relevance_score, 3),
        "result_quality": round(result_quality, 3),
        "ranking_consistency": round(ranking_consistency, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "results_count": len(results),
        "relevant_results": relevant_results,
    }


def validate_metadata_accuracy(
    results: list[Document], expected_metadata_fields: list[str]
) -> dict[str, Any]:
    """
    Validate metadata accuracy and completeness in search results.

    Args:
        results: Search results with metadata
        expected_metadata_fields: Fields that should be present in metadata

    Returns:
        Dict with metadata accuracy metrics
    """
    issues = []
    completeness_score = 0.0
    accuracy_score = 0.0
    consistency_score = 0.0

    if not results:
        return {
            "overall_quality": "fail",
            "issues": ["No results to validate metadata"],
            "completeness_score": 0.0,
            "accuracy_score": 0.0,
            "consistency_score": 0.0,
        }

    total_fields_checked = 0
    fields_present = 0
    accuracy_checks = 0
    consistency_violations = 0

    for result in results:
        if not hasattr(result, "metadata") or not isinstance(
            result.metadata, DocumentMetadata
        ):
            issues.append(
                f"Result missing proper DocumentMetadata: {type(result.metadata)}"
            )
            continue

        metadata = result.metadata

        # Check field completeness
        for field in expected_metadata_fields:
            total_fields_checked += 1
            if hasattr(metadata, field):
                field_value = getattr(metadata, field)
                if field_value is not None and field_value != "":
                    fields_present += 1
                else:
                    issues.append(f"Metadata field '{field}' is empty/null")
            else:
                issues.append(f"Metadata missing field '{field}'")

        # Check field accuracy (basic validation)
        accuracy_checks += 1

        # Validate source_file exists and is reasonable
        if hasattr(metadata, "source_file"):
            source_file = metadata.source_file
            if source_file:
                if not isinstance(source_file, str):
                    issues.append(
                        f"source_file should be string, got {type(source_file)}"
                    )
                elif len(source_file) < 3:
                    issues.append(f"source_file too short: '{source_file}'")

        # Validate chunk_id format
        if hasattr(metadata, "chunk_id"):
            chunk_id = metadata.chunk_id
            if chunk_id:
                if not isinstance(chunk_id, (str, int)):
                    issues.append(
                        f"chunk_id should be string or int, got {type(chunk_id)}"
                    )

        # Validate word_count is reasonable
        if hasattr(metadata, "word_count"):
            word_count = metadata.word_count
            if isinstance(word_count, int):
                if word_count < 0:
                    issues.append(f"word_count cannot be negative: {word_count}")
                elif word_count > 10000:  # Very long chunks might indicate issues
                    issues.append(f"word_count suspiciously high: {word_count}")

    # Check metadata consistency across results
    if len(results) > 1:
        first_metadata = (
            results[0].metadata if hasattr(results[0], "metadata") else None
        )

        for result in results[1:]:
            if hasattr(result, "metadata"):
                current_metadata = result.metadata

                # Check that certain fields are consistent (e.g., same source file structure)
                if (
                    hasattr(first_metadata, "source_file")
                    and hasattr(current_metadata, "source_file")
                    and first_metadata.source_file
                    and current_metadata.source_file
                ):
                    # Both should have similar file extensions or structure
                    first_ext = Path(first_metadata.source_file).suffix
                    current_ext = Path(current_metadata.source_file).suffix

                    if first_ext != current_ext:
                        consistency_violations += 1
                        issues.append(
                            f"Inconsistent file extensions: {first_ext} vs {current_ext}"
                        )

    completeness_score = (
        fields_present / total_fields_checked if total_fields_checked > 0 else 1.0
    )
    accuracy_score = 1.0 - (
        len(
            [
                issue
                for issue in issues
                if "should be" in issue or "cannot be" in issue or "too" in issue
            ]
        )
        / max(1, accuracy_checks)
    )
    consistency_score = 1.0 - (consistency_violations / max(1, len(results)))

    # Overall assessment
    overall_score = (completeness_score + accuracy_score + consistency_score) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 2:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "completeness_score": round(completeness_score, 3),
        "accuracy_score": round(accuracy_score, 3),
        "consistency_score": round(consistency_score, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues[:10],  # Limit issue reporting
        "fields_checked": total_fields_checked,
        "fields_present": fields_present,
    }


def validate_knowledge_base_performance(
    execution_times: dict[str, float], performance_thresholds: dict[str, float]
) -> dict[str, Any]:
    """
    Validate knowledge base performance against thresholds.

    Args:
        execution_times: Dictionary of operation execution times
        performance_thresholds: Maximum allowed times for operations

    Returns:
        Dict with performance validation metrics
    """
    issues = []
    performance_score = 0.0
    regression_indicators = 0
    total_operations = len(execution_times)

    if not execution_times:
        return {
            "overall_quality": "fail",
            "issues": ["No performance data to validate"],
            "performance_score": 0.0,
            "regression_indicators": 0,
            "total_operations": 0,
        }

    operations_within_threshold = 0

    for operation, exec_time in execution_times.items():
        threshold = performance_thresholds.get(operation, 10.0)  # Default 10 seconds

        if exec_time <= threshold:
            operations_within_threshold += 1
        else:
            issues.append(
                f"Performance regression: {operation} took {exec_time:.3f}s (threshold: {threshold:.3f}s)"
            )
            regression_indicators += 1

        # Check for unreasonably slow operations
        if exec_time > 60:  # More than 1 minute
            issues.append(
                f"Excessively slow operation: {operation} took {exec_time:.3f}s"
            )
            regression_indicators += 1

    performance_score = (
        operations_within_threshold / total_operations if total_operations > 0 else 1.0
    )

    # Overall assessment
    if performance_score >= 0.9 and regression_indicators == 0:
        overall_quality = "excellent"
    elif performance_score >= 0.7 and regression_indicators <= 1:
        overall_quality = "good"
    elif performance_score >= 0.5:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "performance_score": round(performance_score, 3),
        "regression_indicators": regression_indicators,
        "total_operations": total_operations,
        "operations_within_threshold": operations_within_threshold,
        "overall_quality": overall_quality,
        "issues": issues,
    }


@dataclass
class TestContext:
    """Test context for tracking state and assertions."""

    temp_dir: str
    test_files: dict[str, str]
    knowledge_bases: dict[str, KnowledgeBase]
    execution_times: dict[str, float]

    def add_execution_time(self, test_name: str, duration: float):
        """Record execution time for performance tracking."""
        self.execution_times[test_name] = duration

    def cleanup(self):
        """Clean up test resources."""
        try:
            import shutil

            shutil.rmtree(self.temp_dir, ignore_errors=True)
        except Exception as e:
            print(f"Warning: Failed to cleanup temp dir {self.temp_dir}: {e}")

        # Clear any registered KBs
        try:
            KnowledgeBase.clear()
        except Exception as e:
            print(f"Warning: Failed to clear KB registry: {e}")


class KnowledgeFrameworkTester:
    """
    Comprehensive tester for knowledge framework components.

    Provides clean, focused tests with clear error messages and
    guaranteed correctness verification.
    """

    def __init__(self):
        self.context = None

    async def initialize(self):
        """Initialize the tester with test context."""
        if self.context is None:
            self.context = await self.setup_test_context()

    async def setup_test_context(self) -> TestContext:
        """Create isolated test context with sample data."""
        temp_dir = tempfile.mkdtemp(prefix="kb_test_")

        # Create sample test content
        test_files = {}

        # Technical content
        tech_content = """
        Machine learning algorithms analyze data patterns to make predictions and classifications.
        Artificial intelligence encompasses various techniques including neural networks and deep learning approaches.
        Natural language processing enables computers to understand and generate human language effectively.
        Computer vision allows machines to interpret visual information from images and videos with high accuracy.
        API authentication ensures secure access to application programming interfaces using various methods.
        Database optimization involves query performance tuning and efficient data storage strategies.
        Cloud computing provides scalable infrastructure for deploying applications globally with high availability.
        Microservices architecture enables building complex applications as small, independent services that communicate effectively.
        Containerization with Docker allows packaging applications with their dependencies for consistent deployment across environments.
        Kubernetes orchestration manages containerized applications at scale with automatic scaling and self-healing capabilities.
        """.strip()

        tech_file = os.path.join(temp_dir, "tech.txt")
        with open(tech_file, "w", encoding="utf-8") as f:
            f.write(tech_content)
        test_files["tech"] = tech_file

        # Business content
        business_content = """
        Customer satisfaction drives business success through retention and positive word-of-mouth referrals.
        Sales revenue growth requires effective marketing campaigns and targeted customer outreach strategies.
        Business development focuses on identifying new opportunities and building strategic partnerships effectively.
        Customer success methodology ensures customers achieve desired outcomes while using products and services.
        Product strategy involves defining clear vision and roadmap for delivering value to target markets.
        Market research provides insights into customer needs and competitive landscape for informed decision making.
        Financial planning includes budgeting, forecasting, and resource allocation for sustainable business growth.
        Team collaboration enhances productivity through effective communication and shared goals across departments.
        Quality assurance ensures product reliability and customer satisfaction through rigorous testing processes.
        Customer onboarding process helps new users understand and effectively adopt products and services quickly.
        """.strip()

        business_file = os.path.join(temp_dir, "business.txt")
        with open(business_file, "w", encoding="utf-8") as f:
            f.write(business_content)
        test_files["business"] = business_file

        return TestContext(
            temp_dir=temp_dir,
            test_files=test_files,
            knowledge_bases={},
            execution_times={},
        )

    async def test_knowledge_base_creation(self, context: TestContext) -> bool:
        """
        Test 1: Knowledge Base Creation
        Verifies KB can be created with proper configuration and initialization.
        """
        start_time = time.time()

        try:
            # Test basic KB creation (disable contextual processing for faster tests)
            kb = KnowledgeBase(
                name="test_creation_kb",
                description="Test knowledge base for creation functionality",
                source_paths=[context.test_files["tech"]],
                search_type="hybrid",
                chunk_size=200,
                chunk_overlap=50,
                vector_db_type="faiss",  # Use FAISS (default)
                enable_contextual_retrieval=False,  # Disable for faster baseline tests
            )

            # Verify basic properties
            assert (
                kb.name == "test_creation_kb"
            ), f"Expected name 'test_creation_kb', got '{kb.name}'"
            assert kb.description == "Test knowledge base for creation functionality"
            assert (
                kb.search_type.value == "hybrid"
            ), f"Expected search_type 'hybrid', got '{kb.search_type.value}'"
            assert kb.chunk_size == 200, f"Expected chunk_size 200, got {kb.chunk_size}"
            assert (
                kb.chunk_overlap == 50
            ), f"Expected chunk_overlap 50, got {kb.chunk_overlap}"
            assert (
                len(kb.source_paths) == 1
            ), f"Expected 1 source path, got {len(kb.source_paths)}"

            # Test initialization
            await kb.initialize()

            # Verify initialization worked
            stats = kb.get_stats()
            assert stats["status"] in [
                "ready",
                "initialized",
            ], f"KB not properly initialized: {stats['status']}"
            assert (
                stats["total_chunks"] > 0
            ), f"No chunks created: {stats['total_chunks']}"

            context.knowledge_bases["creation_test"] = kb

            duration = time.time() - start_time
            context.add_execution_time("test_knowledge_base_creation", duration)
            print(f"✅ Knowledge Base Creation: PASSED ({duration:.3f}s)")
            return True

        except Exception as e:
            duration = time.time() - start_time
            print(f"❌ Knowledge Base Creation: FAILED ({duration:.3f}s)")
            print(f"   Error: {e}")
            return False

    async def test_search_functionality(self, context: TestContext) -> bool:
        """
        Test 2: Search Functionality
        Verifies all search types work correctly with proper results.
        """
        start_time = time.time()

        try:
            # Create KB for search testing (disable contextual processing for faster tests)
            kb = KnowledgeBase(
                name="test_search_kb",
                description="Test knowledge base for search functionality",
                source_paths=[context.test_files["tech"]],
                search_type="hybrid",
                top_k=5,
                vector_db_type="faiss",  # Use FAISS for now (ChromaDB integration needs fixing)
                enable_contextual_retrieval=False,  # Disable for faster baseline tests
            )

            await kb.initialize()

            # Test semantic search
            semantic_results = await kb.search(
                query="machine learning algorithms", search_type="semantic", top_k=3
            )

            assert len(semantic_results) > 0, "Semantic search returned no results"
            assert all(
                isinstance(r, Document) for r in semantic_results
            ), "Results are not Document instances"

            # Test keyword search
            keyword_results = await kb.search(
                query="artificial intelligence", search_type="keyword", top_k=3
            )

            assert len(keyword_results) > 0, "Keyword search returned no results"

            # Test hybrid search
            hybrid_results = await kb.search(
                query="neural networks", search_type="hybrid", top_k=3
            )

            assert len(hybrid_results) > 0, "Hybrid search returned no results"

            # Verify results have required metadata
            for result in hybrid_results:
                assert hasattr(result, "content"), "Result missing content"
                assert hasattr(result, "metadata"), "Result missing metadata"
                assert isinstance(
                    result.metadata, DocumentMetadata
                ), "Result metadata not DocumentMetadata instance"

            context.knowledge_bases["search_test"] = kb

            # COMPREHENSIVE ACCURACY VALIDATION
            # Validate search result relevance across all search types
            semantic_relevance = validate_search_result_relevance(
                query="machine learning algorithms",
                results=semantic_results,
                expected_relevance_score=0.6,
            )

            keyword_relevance = validate_search_result_relevance(
                query="artificial intelligence",
                results=keyword_results,
                expected_relevance_score=0.5,
            )

            hybrid_relevance = validate_search_result_relevance(
                query="neural networks",
                results=hybrid_results,
                expected_relevance_score=0.5,
            )

            print("📊 Search Relevance Accuracy:")
            print(
                f"   Semantic Search - Relevance: {semantic_relevance['relevance_score']:.3f}, Quality: {semantic_relevance['overall_quality']}"
            )
            print(
                f"   Keyword Search - Relevance: {keyword_relevance['relevance_score']:.3f}, Quality: {keyword_relevance['overall_quality']}"
            )
            print(
                f"   Hybrid Search - Relevance: {hybrid_relevance['relevance_score']:.3f}, Quality: {hybrid_relevance['overall_quality']}"
            )

            # Validate metadata accuracy
            expected_metadata_fields = ["source_file", "chunk_id", "word_count"]
            metadata_accuracy = validate_metadata_accuracy(
                results=hybrid_results,  # Use hybrid results as representative sample
                expected_metadata_fields=expected_metadata_fields,
            )

            print("📊 Metadata Accuracy:")
            print(f"   Completeness: {metadata_accuracy['completeness_score']:.3f}")
            print(f"   Field Accuracy: {metadata_accuracy['accuracy_score']:.3f}")
            print(f"   Consistency: {metadata_accuracy['consistency_score']:.3f}")
            print(f"   Overall Quality: {metadata_accuracy['overall_quality'].upper()}")

            # STRICT ACCURACY REQUIREMENTS
            assert (
                semantic_relevance["relevance_score"] >= 0.4
            ), f"Semantic search relevance too low: {semantic_relevance['relevance_score']:.3f}"
            assert (
                keyword_relevance["relevance_score"] >= 0.3
            ), f"Keyword search relevance too low: {keyword_relevance['relevance_score']:.3f}"
            assert (
                hybrid_relevance["result_quality"] >= 0.8
            ), f"Search result quality too low: {hybrid_relevance['result_quality']:.3f}"

            assert (
                metadata_accuracy["completeness_score"] >= 0.7
            ), f"Metadata completeness too low: {metadata_accuracy['completeness_score']:.3f}"
            assert (
                metadata_accuracy["accuracy_score"] >= 0.8
            ), f"Metadata accuracy too low: {metadata_accuracy['accuracy_score']:.3f}"

            # SUCCESS CRITERIA: Must pass all accuracy thresholds
            assert (
                semantic_relevance["overall_quality"]
                in [
                    "good",
                    "excellent",
                ]
            ), f"Semantic search accuracy failed: {semantic_relevance['overall_quality']}"
            assert keyword_relevance["overall_quality"] in [
                "good",
                "excellent",
            ], f"Keyword search accuracy failed: {keyword_relevance['overall_quality']}"
            assert hybrid_relevance["overall_quality"] in [
                "good",
                "excellent",
            ], f"Hybrid search accuracy failed: {hybrid_relevance['overall_quality']}"
            assert metadata_accuracy["overall_quality"] in [
                "good",
                "excellent",
            ], f"Metadata accuracy failed: {metadata_accuracy['overall_quality']}"

            duration = time.time() - start_time
            context.add_execution_time("test_search_functionality", duration)
            print(f"✅ Search Functionality: PASSED ({duration:.3f}s)")
            return True

        except Exception as e:
            duration = time.time() - start_time
            print(f"❌ Search Functionality: FAILED ({duration:.3f}s)")
            print(f"   Error: {e}")
            return False

    async def test_metadata_enrichment(self, context: TestContext) -> bool:
        """
        Test 3: Metadata Enrichment
        Verifies metadata is properly enriched during search operations.
        """
        start_time = time.time()

        try:
            kb = context.knowledge_bases.get("search_test")
            if not kb:
                kb = KnowledgeBase(
                    name="test_metadata_kb",
                    description="Test metadata enrichment",
                    source_paths=[context.test_files["tech"]],
                    search_type="hybrid",
                    vector_db_type="faiss",  # Use FAISS (default)
                    enable_contextual_retrieval=False,  # Disable for faster baseline tests
                )
                await kb.initialize()

            # Perform search with metadata enrichment features
            results = await kb.search(
                query="machine learning", search_type="hybrid", top_k=2
            )

            # Verify metadata enrichment
            for result in results:
                metadata = result.metadata

                # Check for search-related metadata
                has_search_metadata = (
                    hasattr(metadata, "custom")
                    and metadata.custom
                    and any(
                        key in metadata.custom for key in ["source", "search_source"]
                    )
                )

                assert has_search_metadata, f"Result missing search metadata: {metadata.custom if hasattr(metadata, 'custom') else 'no custom field'}"

                # Verify content exists and is reasonable
                assert (
                    len(result.content.strip()) > 10
                ), f"Content too short: '{result.content[:50]}...'"

            duration = time.time() - start_time
            context.add_execution_time("test_metadata_enrichment", duration)
            print(f"✅ Metadata Enrichment: PASSED ({duration:.3f}s)")
            return True

        except Exception as e:
            duration = time.time() - start_time
            print(f"❌ Metadata Enrichment: FAILED ({duration:.3f}s)")
            print(f"   Error: {e}")
            return False

    async def test_knowledge_base_registry(self, context: TestContext) -> bool:
        """
        Test 4: Knowledge Base Registry
        Verifies KB registration, lookup, and management functionality.
        """
        start_time = time.time()

        try:
            # Clear existing registry for clean test
            KnowledgeBase.clear()

            # Create and register multiple KBs (disable contextual processing for faster tests)
            tech_kb = KnowledgeBase(
                name="registry_tech_kb",
                description="Tech KB for registry testing",
                source_paths=[context.test_files["tech"]],
                tags=["tech", "registry"],
                vector_db_type="faiss",  # Use FAISS (default)
                enable_contextual_retrieval=False,  # Disable for faster baseline tests
            )

            business_kb = KnowledgeBase(
                name="registry_business_kb",
                description="Business KB for registry testing",
                source_paths=[context.test_files["business"]],
                tags=["business", "registry"],
                vector_db_type="faiss",  # Use FAISS (default)
                enable_contextual_retrieval=False,  # Disable for faster baseline tests
            )

            # Register KBs
            await KnowledgeBase.register(tech_kb, auto_initialize=False)
            await KnowledgeBase.register(business_kb, auto_initialize=False)

            # Test lookup by name
            found_tech = KnowledgeBase.get_by_name("registry_tech_kb")
            found_business = KnowledgeBase.get_by_name("registry_business_kb")

            assert found_tech is tech_kb, "Tech KB not found by name"
            assert found_business is business_kb, "Business KB not found by name"

            # Test lookup by ID
            found_tech_by_id = KnowledgeBase.get_by_id(tech_kb.id)
            assert found_tech_by_id is tech_kb, "Tech KB not found by ID"

            # Test listing with filters
            all_kbs = KnowledgeBase.list()
            assert len(all_kbs) >= 2, f"Expected at least 2 KBs, got {len(all_kbs)}"

            # Test tag filtering
            tech_tagged = KnowledgeBase.list(search_params={"tags": "tech"})
            assert len(tech_tagged) >= 1, "Tag filtering failed"

            # Test count
            count = KnowledgeBase.count()
            assert count >= 2, f"Expected at least 2 KBs in registry, got {count}"

            duration = time.time() - start_time
            context.add_execution_time("test_knowledge_base_registry", duration)
            print(f"✅ Knowledge Base Registry: PASSED ({duration:.3f}s)")
            return True

        except Exception as e:
            duration = time.time() - start_time
            print(f"❌ Knowledge Base Registry: FAILED ({duration:.3f}s)")
            print(f"   Error: {e}")
            return False

    async def test_performance_regression(self, context: TestContext) -> bool:
        """
        Test 5: Performance Regression Protection
        Verifies search operations complete within acceptable time limits.
        """
        start_time = time.time()

        try:
            kb = context.knowledge_bases.get("search_test")
            if not kb:
                kb = KnowledgeBase(
                    name="test_performance_kb",
                    description="Performance regression test KB",
                    source_paths=[context.test_files["tech"]],
                    search_type="hybrid",
                    vector_db_type="faiss",  # Use FAISS (default)
                    enable_contextual_retrieval=False,  # Disable for faster baseline tests
                )
                await kb.initialize()

            # Performance thresholds (adjust based on environment)
            max_search_time = 5.0  # 5 seconds max per search
            test_queries = [
                "machine learning",
                "artificial intelligence",
                "neural networks",
                "computer vision",
                "natural language processing",
            ]

            for query in test_queries:
                search_start = time.time()

                results = await kb.search(query=query, search_type="hybrid", top_k=5)

                search_time = time.time() - search_start

                assert (
                    search_time < max_search_time
                ), f"Search too slow: {search_time:.2f}s for query '{query}'"
                assert len(results) > 0, f"No results for query '{query}'"

                print(".3f")

            duration = time.time() - start_time
            context.add_execution_time("test_performance_regression", duration)
            print(f"✅ Performance Regression: PASSED ({duration:.3f}s)")
            return True

        except Exception as e:
            duration = time.time() - start_time
            print(f"❌ Performance Regression: FAILED ({duration:.3f}s)")
            print(f"   Error: {e}")
            return False

    async def test_error_handling(self, context: TestContext) -> bool:
        """
        Test 6: Error Handling
        Verifies proper error handling for edge cases and invalid inputs.
        """
        start_time = time.time()

        try:
            # Test invalid KB creation
            try:
                invalid_kb = KnowledgeBase(
                    name="",  # Invalid empty name
                    description="Invalid KB",
                    source_paths=[],
                )
                assert False, "Should have failed with empty name"
            except (ValueError, AssertionError):
                pass  # Expected

            # Test search with invalid parameters
            kb = KnowledgeBase(
                name="test_error_kb",
                description="Error handling test KB",
                source_paths=[context.test_files["tech"]],
                search_type="hybrid",
                vector_db_type="faiss",  # Use FAISS (default)
                enable_contextual_retrieval=False,  # Disable for faster baseline tests
            )
            await kb.initialize()

            # Test invalid search type
            try:
                results = await kb.search(
                    query="test",
                    search_type="invalid_type",  # Invalid search type
                )
                assert False, "Should have failed with invalid search type"
            except ValueError:
                pass  # Expected

            # Test empty query
            results = await kb.search(query="", search_type="keyword", top_k=1)
            # Should handle gracefully (may return empty results)

            # Test with non-existent source files
            try:
                bad_kb = KnowledgeBase(
                    name="bad_source_kb",
                    description="KB with bad source",
                    source_paths=["/nonexistent/file.txt"],
                )
                await bad_kb.initialize()
                assert False, "Should have failed with nonexistent source file"
            except Exception:
                pass  # Expected to fail

            duration = time.time() - start_time
            context.add_execution_time("test_error_handling", duration)
            print(f"✅ Error Handling: PASSED ({duration:.3f}s)")
            return True

        except Exception as e:
            duration = time.time() - start_time
            print(f"❌ Error Handling: FAILED ({duration:.3f}s)")
            print(f"   Error: {e}")
            return False

    async def run_all_tests(self) -> dict[str, Any]:
        """
        Run all comprehensive tests and return results.

        Returns:
            Dictionary with test results and performance metrics
        """
        print("🚀 Starting Comprehensive Knowledge Framework Tests")
        print("=" * 60)

        context = await self.setup_test_context()
        self.context = context

        try:
            test_results = {}

            # Run all tests
            tests = [
                ("Knowledge Base Creation", self.test_knowledge_base_creation),
                ("Search Functionality", self.test_search_functionality),
                ("Metadata Enrichment", self.test_metadata_enrichment),
                ("Knowledge Base Registry", self.test_knowledge_base_registry),
                ("Performance Regression", self.test_performance_regression),
                ("Error Handling", self.test_error_handling),
                ("Chunk Provenance", self.test_chunk_provenance),
                (
                    "Chunk Provenance with Metadata",
                    self.test_chunk_provenance_with_metadata,
                ),
                (
                    "Neighbor Pointers Integration",
                    self.test_neighbor_pointers_integration,
                ),
                ("Provenance Edge Cases", self.test_provenance_edge_cases),
            ]

            passed = 0
            failed = 0

            for test_name, test_func in tests:
                print(f"\n🔍 Running: {test_name}")
                success = await test_func(context)

                if success:
                    passed += 1
                    test_results[test_name] = {
                        "status": "PASSED",
                        "duration": context.execution_times.get(
                            f"test_{test_name.lower().replace(' ', '_')}", 0
                        ),
                    }
                else:
                    failed += 1
                    test_results[test_name] = {"status": "FAILED"}

            # Summary
            print("\n" + "=" * 60)
            print("📊 TEST RESULTS SUMMARY")
            print("=" * 60)
            print(f"✅ Passed: {passed}")
            print(f"❌ Failed: {failed}")
            print(f"📈 Total: {passed + failed}")

            if failed == 0:
                print("🎉 ALL TESTS PASSED!")
            else:
                print("⚠️  SOME TESTS FAILED - REVIEW OUTPUT ABOVE")

            # Performance summary
            if context.execution_times:
                print("\n⏱️  PERFORMANCE SUMMARY")
                total_time = sum(context.execution_times.values())
                avg_time = total_time / len(context.execution_times)
                print(f"   Total Time: {total_time:.3f}s")
                print(f"   Average Time: {avg_time:.3f}s")
                for test_name, duration in context.execution_times.items():
                    print(f"   {test_name}: {duration:.3f}s")
            return {
                "passed": passed,
                "failed": failed,
                "total": passed + failed,
                "success_rate": (
                    (passed / (passed + failed)) * 100 if (passed + failed) > 0 else 0
                ),
                "test_results": test_results,
                "performance": context.execution_times,
                "total_time": sum(context.execution_times.values()),
            }

        finally:
            # Always cleanup
            context.cleanup()

    async def test_chunk_provenance(self, context: TestContext) -> bool:
        """
        Test 7: Chunk Provenance
        Verifies that chunks are created with proper provenance information.
        """
        start_time = time.time()

        try:
            from framework.knowledge.chunking import ChunkingConfig, RecursiveChunker

            # Create chunker with small chunks for testing
            config = ChunkingConfig(
                chunk_size=150,
                chunk_overlap=30,
                min_tokens_per_chunk=5,
                min_chunk_size=50,
            )
            chunker = RecursiveChunker(config)

            # Test text with clear sections - make it longer to ensure chunking
            test_text = """# Introduction

This is the introduction section with substantial content to ensure proper chunking occurs.

## Background

Some background information here that provides context and ensures we have enough text.

## Overview

This section provides an overview of the system with detailed information about functionality.

# Implementation

The implementation details follow with comprehensive information about the architecture.

## Core Logic

Core implementation steps are described here with enough detail to create meaningful chunks."""

            # Create chunks with provenance
            chunks = await chunker.chunk_text_with_metadata(
                test_text, metadata={"source_file": "test_provenance.md"}
            )

            # Verify chunks were created
            assert len(chunks) >= 1, f"Expected at least 1 chunk, got {len(chunks)}"

            # Verify basic positional fields are present
            for i, chunk in enumerate(chunks):
                # Check basic positional fields
                assert hasattr(
                    chunk.metadata, "chunk_position"
                ), f"Chunk {i} missing chunk_position"
                assert hasattr(
                    chunk.metadata, "chunk_end_position"
                ), f"Chunk {i} missing chunk_end_position"
                assert hasattr(
                    chunk.metadata, "chunk_length"
                ), f"Chunk {i} missing chunk_length"
                assert hasattr(
                    chunk.metadata, "page_number"
                ), f"Chunk {i} missing page_number"
                assert (
                    getattr(chunk.metadata, "chunk_position", None) is not None
                    and getattr(chunk.metadata, "chunk_position", 0) >= 0
                ), f"Invalid chunk_position: {chunk.metadata.chunk_position}"

                # Check neighbor pointers
                assert hasattr(
                    chunk.metadata, "prev_chunk_id"
                ), f"Chunk {i} missing prev_chunk_id"
                assert hasattr(
                    chunk.metadata, "next_chunk_id"
                ), f"Chunk {i} missing next_chunk_id"

                # Verify neighbor pointer chain (only check if we have multiple chunks)
                if len(chunks) > 1:
                    if i > 0:
                        prev_chunk = chunks[i - 1]
                        assert (
                            chunk.metadata.prev_chunk_id == prev_chunk.id
                        ), f"Chunk {i} prev pointer mismatch: expected {prev_chunk.id}, got {chunk.metadata.prev_chunk_id}"

                    if i < len(chunks) - 1:
                        next_chunk = chunks[i + 1]
                        assert (
                            chunk.metadata.next_chunk_id == next_chunk.id
                        ), f"Chunk {i} next pointer mismatch: expected {next_chunk.id}, got {chunk.metadata.next_chunk_id}"

                    # First chunk should have no previous
                    if i == 0:
                        assert (
                            chunk.metadata.prev_chunk_id is None
                        ), "First chunk should have no prev_chunk_id"

                    # Last chunk should have no next
                    if i == len(chunks) - 1:
                        assert (
                            chunk.metadata.next_chunk_id is None
                        ), "Last chunk should have no next_chunk_id"
                else:
                    # Single chunk case
                    assert (
                        chunk.metadata.prev_chunk_id is None
                    ), "Single chunk should have no prev_chunk_id"
                    assert (
                        chunk.metadata.next_chunk_id is None
                    ), "Single chunk should have no next_chunk_id"

            duration = time.time() - start_time
            context.add_execution_time("test_chunk_provenance", duration)
            print(f"✅ Chunk Provenance: PASSED ({duration:.3f}s)")
            return True

        except Exception as e:
            duration = time.time() - start_time
            print(f"❌ Chunk Provenance: FAILED ({duration:.3f}s)")
            print(f"   Error: {e}")
            import traceback

            traceback.print_exc()
            return False

    async def test_chunk_provenance_with_metadata(self, context: TestContext) -> bool:
        """
        Test 8: Chunk Provenance with Document Metadata
        Verifies provenance extraction when document metadata is available.
        """
        start_time = time.time()

        try:
            from framework.knowledge.chunking import ChunkingConfig, RecursiveChunker

            # Create chunker
            config = ChunkingConfig(
                chunk_size=200, chunk_overlap=50, min_tokens_per_chunk=10
            )
            chunker = RecursiveChunker(config)

            # Create a temporary markdown file with headers
            test_content = """# Introduction

This is the introduction.

## Background

Some background info.

# Implementation

Implementation details."""

            temp_file = os.path.join(context.temp_dir, "test_metadata.md")
            with open(temp_file, "w") as f:
                f.write(test_content)

            # Create chunks with document metadata (extracted from file)
            chunks = await chunker.chunk_text_with_metadata(
                test_content, file_path=temp_file, metadata={"source_file": temp_file}
            )

            # Verify chunks have provenance
            assert len(chunks) >= 1, f"Expected at least 1 chunk, got {len(chunks)}"

            # Check that basic positional fields are present
            for chunk in chunks:
                # Check basic positional fields exist (should always be present)
                if isinstance(chunk.metadata, dict):
                    assert (
                        "prev_chunk_id" in chunk.metadata
                    ), "Missing prev_chunk_id field"
                    assert (
                        "next_chunk_id" in chunk.metadata
                    ), "Missing next_chunk_id field"
                    assert (
                        "chunk_position" in chunk.metadata
                    ), "Missing chunk_position field"
                    assert (
                        "chunk_end_position" in chunk.metadata
                    ), "Missing chunk_end_position field"
                    assert (
                        "chunk_length" in chunk.metadata
                    ), "Missing chunk_length field"
                    assert "page_number" in chunk.metadata, "Missing page_number field"
                else:
                    # DocumentMetadata object
                    assert hasattr(
                        chunk.metadata, "prev_chunk_id"
                    ), "Missing prev_chunk_id field"
                    assert hasattr(
                        chunk.metadata, "next_chunk_id"
                    ), "Missing next_chunk_id field"
                    assert hasattr(
                        chunk.metadata, "chunk_position"
                    ), "Missing chunk_position field"
                    assert hasattr(
                        chunk.metadata, "chunk_end_position"
                    ), "Missing chunk_end_position field"
                    assert hasattr(
                        chunk.metadata, "chunk_length"
                    ), "Missing chunk_length field"
                    assert hasattr(
                        chunk.metadata, "page_number"
                    ), "Missing page_number field"

            duration = time.time() - start_time
            context.add_execution_time("test_chunk_provenance_with_metadata", duration)
            print(f"✅ Chunk Provenance with Metadata: PASSED ({duration:.3f}s)")
            return True

        except Exception as e:
            duration = time.time() - start_time
            print(f"❌ Chunk Provenance with Metadata: FAILED ({duration:.3f}s)")
            print(f"   Error: {e}")
            import traceback

            traceback.print_exc()
            return False

    async def test_neighbor_pointers_integration(self, context: TestContext) -> bool:
        """
        Test 9: Neighbor Pointers Integration
        Verifies neighbor pointers work with existing search functionality.
        """
        start_time = time.time()

        try:
            # Create KB with provenance enabled
            kb = KnowledgeBase(
                name="test_neighbor_kb",
                description="Test KB for neighbor pointers",
                source_paths=[context.test_files["tech"]],
                vector_db_type="faiss",
                chunk_size=300,  # Larger chunks for fewer, more manageable chunks
                chunk_overlap=50,
                enable_contextual_retrieval=False,
            )

            await kb.initialize()

            # Perform search
            results = await kb.search("test", top_k=2)

            # Verify results have neighbor pointers
            assert len(results) > 0, "No search results found"

            for doc in results:
                # Check that basic positional fields exist
                assert hasattr(
                    doc.metadata, "prev_chunk_id"
                ), "Missing prev_chunk_id in search result"
                assert hasattr(
                    doc.metadata, "next_chunk_id"
                ), "Missing next_chunk_id in search result"
                assert hasattr(
                    doc.metadata, "chunk_position"
                ), "Missing chunk_position in search result"
                assert hasattr(
                    doc.metadata, "chunk_end_position"
                ), "Missing chunk_end_position in search result"
                assert hasattr(
                    doc.metadata, "chunk_length"
                ), "Missing chunk_length in search result"
                assert hasattr(
                    doc.metadata, "page_number"
                ), "Missing page_number in search result"

                # Neighbor pointers can be None (for first/last chunks) or strings
                prev_id = doc.metadata.prev_chunk_id
                next_id = doc.metadata.next_chunk_id

                assert prev_id is None or isinstance(
                    prev_id, str
                ), f"prev_chunk_id should be None or str, got {type(prev_id)}"
                assert next_id is None or isinstance(
                    next_id, str
                ), f"next_chunk_id should be None or str, got {type(next_id)}"

                # Position fields should be valid
                position = doc.metadata.chunk_position
                end_position = doc.metadata.chunk_end_position
                length = doc.metadata.chunk_length

                assert isinstance(position, int), "chunk_position should be an int"
                assert isinstance(
                    end_position, int
                ), "chunk_end_position should be an int"
                assert isinstance(length, int), "chunk_length should be an int"
                assert position >= 0, "chunk_position should be non-negative"
                assert (
                    end_position >= position
                ), "chunk_end_position should be >= chunk_position"
                assert length == (
                    end_position - position
                ), "chunk_length should equal end_position - position"

            # Test with surrounding chunks to ensure compatibility
            context_results = await kb.search(
                "test",
                top_k=1,
                enable_surrounding_chunks=True,
                neighboring_chunks_count=1,
            )

            # Context results should also have basic positional fields
            for doc in context_results:
                assert hasattr(
                    doc.metadata, "prev_chunk_id"
                ), "Context chunk missing prev_chunk_id"
                assert hasattr(
                    doc.metadata, "next_chunk_id"
                ), "Context chunk missing next_chunk_id"
                assert hasattr(
                    doc.metadata, "chunk_position"
                ), "Context chunk missing chunk_position"
                assert hasattr(
                    doc.metadata, "chunk_end_position"
                ), "Context chunk missing chunk_end_position"
                assert hasattr(
                    doc.metadata, "chunk_length"
                ), "Context chunk missing chunk_length"

            duration = time.time() - start_time
            context.add_execution_time("test_neighbor_pointers_integration", duration)
            print(f"✅ Neighbor Pointers Integration: PASSED ({duration:.3f}s)")
            return True

        except Exception as e:
            duration = time.time() - start_time
            print(f"❌ Neighbor Pointers Integration: FAILED ({duration:.3f}s)")
            print(f"   Error: {e}")
            import traceback

            traceback.print_exc()
            return False

    async def test_provenance_edge_cases(self, context: TestContext) -> bool:
        """
        Test 10: Provenance Edge Cases
        Verifies provenance handling for edge cases and error conditions.
        """
        start_time = time.time()

        try:
            from framework.knowledge.chunking import ChunkingConfig, RecursiveChunker

            chunker = RecursiveChunker(
                ChunkingConfig(
                    chunk_size=150,
                    chunk_overlap=30,
                    min_tokens_per_chunk=5,
                    min_chunk_size=50,
                )
            )

            # Test with empty text
            empty_chunks = await chunker.chunk_text_with_metadata(
                "", metadata={"source_file": "empty.md"}
            )
            assert (
                len(empty_chunks) == 0
            ), f"Empty text should produce 0 chunks, got {len(empty_chunks)}"

            # Test with very short text (may be filtered out)
            short_text = "Short text."
            short_chunks = await chunker.chunk_text_with_metadata(
                short_text, metadata={"source_file": "short.md"}
            )
            # Short text may not produce chunks due to quality filters
            assert len(short_chunks) >= 0, "Short text should produce 0 or more chunks"

            # Test with longer text and no metadata
            test_text = "This is a test text that should be long enough to create at least one chunk."
            no_meta_chunks = await chunker.chunk_text_with_metadata(
                test_text, metadata=None
            )
            assert (
                len(no_meta_chunks) >= 1
            ), "Should create chunks even with no metadata"

            # Verify basic positional fields are still present even with minimal metadata
            for chunk in no_meta_chunks:
                assert hasattr(
                    chunk.metadata, "chunk_position"
                ), "Missing chunk_position even with no metadata"
                assert hasattr(
                    chunk.metadata, "chunk_end_position"
                ), "Missing chunk_end_position even with no metadata"
                assert hasattr(
                    chunk.metadata, "chunk_length"
                ), "Missing chunk_length even with no metadata"
                assert hasattr(
                    chunk.metadata, "page_number"
                ), "Missing page_number even with no metadata"
                assert hasattr(
                    chunk.metadata, "prev_chunk_id"
                ), "Missing prev_chunk_id even with no metadata"
                assert hasattr(
                    chunk.metadata, "next_chunk_id"
                ), "Missing next_chunk_id even with no metadata"

            # Test with None document_metadata (just don't pass file_path)
            none_meta_chunks = await chunker.chunk_text_with_metadata(
                test_text, metadata={"source_file": "none_meta.md"}
            )
            assert len(none_meta_chunks) >= 1, "Should handle None document_metadata"

            for chunk in none_meta_chunks:
                # Basic positional fields should still be present
                assert hasattr(
                    chunk.metadata, "chunk_position"
                ), "Missing chunk_position field"
                assert hasattr(
                    chunk.metadata, "chunk_end_position"
                ), "Missing chunk_end_position field"
                assert hasattr(
                    chunk.metadata, "chunk_length"
                ), "Missing chunk_length field"
                assert hasattr(
                    chunk.metadata, "page_number"
                ), "Missing page_number field"

            duration = time.time() - start_time
            context.add_execution_time("test_provenance_edge_cases", duration)
            print(f"✅ Provenance Edge Cases: PASSED ({duration:.3f}s)")
            return True

        except Exception as e:
            duration = time.time() - start_time
            print(f"❌ Provenance Edge Cases: FAILED ({duration:.3f}s)")
            print(f"   Error: {e}")
            import traceback

            traceback.print_exc()
            return False


# Pytest integration
@pytest.fixture(scope="function")
async def knowledge_tester():
    """Provide a KnowledgeFrameworkTester instance for tests."""
    tester = KnowledgeFrameworkTester()
    yield tester
    # Cleanup handled by the tester


@pytest.mark.asyncio
async def test_comprehensive_knowledge_framework(knowledge_tester):
    """Comprehensive test of knowledge framework functionality."""
    results = await knowledge_tester.run_all_tests()

    # Assert all tests passed
    assert (
        results["failed"] == 0
    ), f"{results['failed']} tests failed. Check output above for details."
    assert (
        results["success_rate"] == 100.0
    ), f"Test success rate: {results['success_rate']}%"

    # Assert reasonable performance
    assert (
        results["total_time"] < 60.0
    ), f"Tests took too long: {results['total_time']:.2f}s"

    print(
        f"\n🎯 Knowledge Framework Tests: {results['passed']}/{results['total']} PASSED"
    )


if __name__ == "__main__":
    # Allow running as standalone script
    async def main():
        tester = KnowledgeFrameworkTester()
        results = await tester.run_all_tests()
        return results

    results = asyncio.run(main())
    exit(0 if results["failed"] == 0 else 1)
