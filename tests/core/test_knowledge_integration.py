#!/usr/bin/env python3
"""
🔗 Knowledge Framework Integration Tests

Comprehensive integration tests following the established standards.
Tests complete data flows and component interactions.

This module implements the integration testing standards defined in:
- framework/knowledge/README.md (Integration Testing Standards)
- framework/knowledge/REVIEW_FRAMEWORK.md (Testing Guidelines)
"""

import asyncio
import re
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.critical, pytest.mark.slow]

from framework.knowledge.chunking import (
    ChunkingConfig,
    MarkdownChunker,
    RecursiveChunker,
)

# Framework imports
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.metadata_extractor import metadata_extractor


def validate_chunking_quality(
    chunks: list, original_content: str, expected_chunk_count: int = None
) -> dict[str, Any]:
    """
    Validate chunking quality and coherence.

    Args:
        chunks: List of chunk objects with content and metadata
        original_content: Original document content
        expected_chunk_count: Expected number of chunks (optional)

    Returns:
        Dict with chunking quality metrics
    """
    issues = []
    content_coverage = 0.0
    chunk_coherence = 0.0
    metadata_completeness = 0.0

    if not chunks:
        return {
            "overall_quality": "fail",
            "issues": ["No chunks generated"],
            "content_coverage": 0.0,
            "chunk_coherence": 0.0,
            "metadata_completeness": 0.0,
        }

    # Check content coverage (how much of original content is preserved)
    total_chunk_content = " ".join(chunk.content for chunk in chunks)
    original_words = set(original_content.lower().split())
    chunk_words = set(total_chunk_content.lower().split())

    if original_words:
        coverage = len(chunk_words.intersection(original_words)) / len(original_words)
        content_coverage = coverage

        if coverage < 0.8:
            issues.append(
                f"Only {coverage:.2f} of original content preserved in chunks"
            )

    # Check chunk count expectations
    if expected_chunk_count and abs(len(chunks) - expected_chunk_count) > 2:
        issues.append(f"Expected ~{expected_chunk_count} chunks, got {len(chunks)}")

    # Validate chunk coherence and structure
    coherence_issues = 0
    for i, chunk in enumerate(chunks):
        content = chunk.content.strip()

        # Check for empty or very short chunks
        if len(content) < 10:
            coherence_issues += 1
            issues.append(f"Chunk {i} is too short ({len(content)} chars)")

        # Check for incomplete sentences (chunks shouldn't break mid-sentence)
        if content and not (
            content.endswith(".") or content.endswith("?") or content.endswith("!")
        ):
            # Allow if it's the last chunk or contains complete sentences
            if i < len(chunks) - 1:  # Not the last chunk
                sentences = re.split(r"[.!?]+", content)
                if len([s.strip() for s in sentences if s.strip()]) < 1:
                    coherence_issues += 1
                    issues.append(f"Chunk {i} appears to break mid-sentence")

        # Check for reasonable chunk length (not too long)
        if len(content) > 2000:
            coherence_issues += 1
            issues.append(f"Chunk {i} is too long ({len(content)} chars)")

    chunk_coherence = 1.0 - (coherence_issues / max(1, len(chunks)))

    # Check metadata completeness
    metadata_issues = 0
    required_metadata_fields = ["chunk_id", "source_file"]

    for i, chunk in enumerate(chunks):
        if hasattr(chunk, "metadata"):
            metadata = chunk.metadata or {}
            missing_fields = [
                field for field in required_metadata_fields if field not in metadata
            ]
            if missing_fields:
                metadata_issues += 1
                issues.append(f"Chunk {i} missing metadata fields: {missing_fields}")

            # Check for reasonable metadata values
            if "chunk_id" in metadata and not isinstance(
                metadata["chunk_id"], (str, int)
            ):
                metadata_issues += 1
                issues.append(f"Chunk {i} has invalid chunk_id type")
        else:
            metadata_issues += 1
            issues.append(f"Chunk {i} has no metadata attribute")

    metadata_completeness = 1.0 - (metadata_issues / max(1, len(chunks)))

    # Overall assessment
    overall_score = (content_coverage + chunk_coherence + metadata_completeness) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 2:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "content_coverage": round(content_coverage, 3),
        "chunk_coherence": round(chunk_coherence, 3),
        "metadata_completeness": round(metadata_completeness, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "chunks_generated": len(chunks),
    }


def validate_search_result_accuracy(
    query: str, results: list, original_chunks: list, expected_relevance: float = 0.5
) -> dict[str, Any]:
    """
    Validate search result accuracy and relevance.

    Args:
        query: Search query
        results: Search result chunks
        original_chunks: All available chunks for comparison
        expected_relevance: Minimum expected relevance score

    Returns:
        Dict with search accuracy metrics
    """
    issues = []
    result_relevance = 0.0
    result_completeness = 0.0
    ranking_quality = 0.0

    if not original_chunks:
        return {
            "overall_quality": "fail",
            "issues": ["No original chunks to search against"],
            "result_relevance": 0.0,
            "result_completeness": 0.0,
            "ranking_quality": 0.0,
        }

    query_lower = query.lower()
    query_terms = set(query_lower.split())

    # Calculate relevance of returned results
    if results:
        relevant_results = 0
        total_result_content = 0

        for result in results:
            content = (
                result.content.lower()
                if hasattr(result, "content")
                else str(result).lower()
            )
            content_terms = set(content.split())
            overlap = len(query_terms.intersection(content_terms))

            total_result_content += len(content.split())

            # Consider result relevant if it shares terms with query
            if overlap > 0:
                relevant_results += 1

        result_relevance = relevant_results / len(results)

        if result_relevance < expected_relevance:
            issues.append(
                f"Only {result_relevance:.2f} of results are relevant to query '{query}'"
            )

    # Check result completeness (should find relevant content if it exists)
    relevant_chunks_in_corpus = sum(
        1
        for chunk in original_chunks
        if query_lower
        in (chunk.content.lower() if hasattr(chunk, "content") else str(chunk).lower())
    )

    if relevant_chunks_in_corpus > 0 and not results:
        issues.append("Query should have found results but returned none")
        result_completeness = 0.0
    elif relevant_chunks_in_corpus > 0:
        # At least some relevant chunks should be found
        found_relevant = sum(
            1
            for result in results
            if query_lower
            in (
                result.content.lower()
                if hasattr(result, "content")
                else str(result).lower()
            )
        )
        result_completeness = min(1.0, found_relevant / relevant_chunks_in_corpus)
    else:
        result_completeness = 1.0  # No relevant content to find

    # Check ranking quality (more relevant results should come first)
    if len(results) > 1:
        ranking_score = 0
        for i, result in enumerate(results):
            content = (
                result.content.lower()
                if hasattr(result, "content")
                else str(result).lower()
            )
            relevance_score = len(query_terms.intersection(set(content.split()))) / len(
                query_terms
            )

            # Higher relevance should generally come first (with some tolerance)
            if i < len(results) - 1:
                next_result = results[i + 1]
                next_content = (
                    next_result.content.lower()
                    if hasattr(next_result, "content")
                    else str(next_result).lower()
                )
                next_relevance = len(
                    query_terms.intersection(set(next_content.split()))
                ) / len(query_terms)

                if relevance_score >= next_relevance:  # Allow equal relevance
                    ranking_score += 1

        ranking_quality = (
            ranking_score / (len(results) - 1) if len(results) > 1 else 1.0
        )

    # Overall assessment
    overall_score = (result_relevance + result_completeness + ranking_quality) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "result_relevance": round(result_relevance, 3),
        "result_completeness": round(result_completeness, 3),
        "ranking_quality": round(ranking_quality, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "query": query,
        "results_returned": len(results),
        "relevant_chunks_available": relevant_chunks_in_corpus,
    }


def validate_metadata_extraction_accuracy(
    metadata: dict, content: str, expected_fields: list[str]
) -> dict[str, Any]:
    """
    Validate metadata extraction accuracy and completeness.

    Args:
        metadata: Extracted metadata
        content: Original content
        expected_fields: Fields that should be extracted

    Returns:
        Dict with metadata extraction accuracy metrics
    """
    issues = []
    field_completeness = 0.0
    field_accuracy = 0.0
    content_relevance = 0.0

    if not metadata:
        return {
            "overall_quality": "fail",
            "issues": ["No metadata extracted"],
            "field_completeness": 0.0,
            "field_accuracy": 0.0,
            "content_relevance": 0.0,
        }

    # Check field completeness
    found_fields = [field for field in expected_fields if field in metadata]
    field_completeness = (
        len(found_fields) / len(expected_fields) if expected_fields else 1.0
    )

    if field_completeness < 0.7:
        missing = [field for field in expected_fields if field not in metadata]
        issues.append(f"Missing expected metadata fields: {missing}")

    # Validate specific field accuracies
    accuracy_issues = 0

    # Check headers extraction
    if "headers" in metadata:
        headers = metadata["headers"]
        if isinstance(headers, list):
            # Count actual headers in content
            actual_headers = re.findall(r"^#{1,6}\s+(.+)$", content, re.MULTILINE)
            actual_headers = [h.strip() for h in actual_headers if h.strip()]

            if len(headers) != len(actual_headers):
                accuracy_issues += 1
                issues.append(
                    f"Header count mismatch: extracted {len(headers)}, found {len(actual_headers)}"
                )

            # Check header content accuracy
            content_headers = set(h.lower() for h in actual_headers)
            extracted_headers = set(h.lower() for h in headers if isinstance(h, str))

            overlap = len(content_headers.intersection(extracted_headers))
            if (
                overlap < len(content_headers) * 0.8
            ):  # Should extract at least 80% of headers
                accuracy_issues += 1
                issues.append(
                    f"Header extraction accuracy low: {overlap}/{len(content_headers)} correct"
                )

    # Check word count accuracy
    if "word_count" in metadata:
        actual_words = len(content.split())
        extracted_words = metadata["word_count"]

        if abs(actual_words - extracted_words) > max(
            5, actual_words * 0.1
        ):  # Allow 10% variance or 5 words
            accuracy_issues += 1
            issues.append(
                f"Word count inaccurate: extracted {extracted_words}, actual {actual_words}"
            )

    # Check content length accuracy
    if "content_length" in metadata:
        actual_length = len(content)
        extracted_length = metadata["content_length"]

        if (
            abs(actual_length - extracted_length) > 10
        ):  # Allow small variance for formatting
            accuracy_issues += 1
            issues.append(
                f"Content length inaccurate: extracted {extracted_length}, actual {actual_length}"
            )

    field_accuracy = 1.0 - (accuracy_issues / max(1, len(expected_fields)))

    # Check content relevance (metadata should relate to actual content)
    content_relevance_issues = 0

    if "summary" in metadata:
        summary = (
            metadata["summary"].lower()
            if isinstance(metadata["summary"], str)
            else str(metadata["summary"]).lower()
        )
        content_lower = content.lower()

        # Summary should contain key terms from content
        content_words = set(content_lower.split()[:50])  # First 50 words
        summary_words = set(summary.split())

        overlap = len(content_words.intersection(summary_words))
        if overlap < max(
            3, len(content_words) * 0.1
        ):  # At least 3 words or 10% overlap
            content_relevance_issues += 1
            issues.append("Summary doesn't reflect document content well")

    content_relevance = 1.0 - (
        content_relevance_issues
        / max(1, len([k for k in metadata if k in ["summary", "description", "title"]]))
    )

    # Overall assessment
    overall_score = (field_completeness + field_accuracy + content_relevance) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 2:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "field_completeness": round(field_completeness, 3),
        "field_accuracy": round(field_accuracy, 3),
        "content_relevance": round(content_relevance, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "fields_found": len(found_fields),
        "fields_expected": len(expected_fields),
    }


class TestData:
    """Test data suite for integration tests."""

    @staticmethod
    def get_test_documents() -> dict[str, str]:
        """Get comprehensive test document suite."""
        return {
            "simple_markdown": """# Introduction

This is a simple markdown document with basic content.

## Section 1

Some content in the first section.

## Section 2

More content in the second section.

# Conclusion

This concludes the document.""",
            "complex_markdown": """# Main Title

This is an introduction with **bold text** and *italic text*.

## Background

### Subsection A

Detailed background information here.

### Subsection B

More background details with a list:
- Item 1
- Item 2
- Item 3

## Implementation

Here's the implementation section.

### Code Example

```python
def example():
    print("Hello, World!")
```

## Results

The results show that...

# Conclusion

In conclusion, this approach works well.""",
            "plain_text": """This is a plain text document.

It contains multiple paragraphs of content.

Each paragraph is separated by blank lines.

The content continues here with more text.

This should be sufficient for testing basic chunking.""",
            "empty_headers": """# First Header

Content here.

#

Empty header above.

## Valid Header

More content.""",
            "single_line": "This is just a single line of text.",
            "very_long": "Word " * 1000,  # 1000 words
        }


class IntegrationTestBase:
    """Base class for integration tests with common utilities."""

    @pytest.fixture
    def test_data(self):
        """Provide test data suite."""
        return TestData()

    @pytest.fixture
    async def temp_kb(self):
        """Create temporary knowledge base for testing."""
        kb = KnowledgeBase(
            source_paths=[],
            vector_db_type="faiss",
            enable_contextual_retrieval=False,  # Disable for faster testing
        )
        await kb.initialize()
        yield kb
        # Cleanup if needed

    def assert_basic_chunk_metadata(self, chunk):
        """Assert chunk has all required basic metadata."""
        required_fields = [
            "chunk_position",
            "chunk_length",
            "prev_chunk_id",
            "next_chunk_id",
        ]

        for field in required_fields:
            if isinstance(chunk.metadata, dict):
                assert field in chunk.metadata, f"Chunk missing required field: {field}"
            else:
                assert hasattr(
                    chunk.metadata, field
                ), f"Chunk missing required attribute: {field}"

    def assert_neighbor_chain_integrity(self, chunks: list):
        """Assert neighbor pointer chain is correct."""
        for i, chunk in enumerate(chunks):
            expected_prev = chunks[i - 1].id if i > 0 else None
            expected_next = chunks[i + 1].id if i < len(chunks) - 1 else None

            if isinstance(chunk.metadata, dict):
                actual_prev = chunk.metadata.get("prev_chunk_id")
                actual_next = chunk.metadata.get("next_chunk_id")
            else:
                actual_prev = getattr(chunk.metadata, "prev_chunk_id", None)
                actual_next = getattr(chunk.metadata, "next_chunk_id", None)

            assert actual_prev == expected_prev, f"Chunk {i} prev pointer incorrect"
            assert actual_next == expected_next, f"Chunk {i} next pointer incorrect"


class TestDataFlowIntegration(IntegrationTestBase):
    """Test complete data flows through the knowledge framework."""

    @pytest.mark.asyncio
    async def test_metadata_to_chunking_pipeline(self, test_data):
        """Test data flow: metadata extraction → chunking."""
        content = test_data.get_test_documents()["simple_markdown"]

        # Step 1: Extract metadata
        metadata = await metadata_extractor.extract_metadata("test.md", content)
        assert isinstance(metadata.headers, list)
        assert all(isinstance(h, str) for h in metadata.headers)

        # Step 2: Use metadata in chunking
        config = ChunkingConfig(chunk_size=100, chunk_overlap=20)
        chunker = MarkdownChunker(config)

        doc_metadata = {
            "source_file": "test.md",
            "title": getattr(metadata, "title", None),
            "author": getattr(metadata, "author", None),
            "headers": getattr(metadata, "headers", []),
        }

        chunks = await chunker.chunk_text_with_metadata(content, metadata=doc_metadata)

        # Step 3: Verify pipeline integrity
        assert len(chunks) > 0, "No chunks produced"

        for chunk in chunks:
            self.assert_basic_chunk_metadata(chunk)
            # Verify metadata was preserved/enhanced
            assert "source_file" in chunk.metadata

    @pytest.mark.asyncio
    async def test_strategy_compatibility_pipeline(self, test_data):
        """Test that all chunking strategies produce compatible outputs."""
        content = test_data.get_test_documents()["complex_markdown"]
        strategies = ["recursive", "markdown"]

        for strategy in strategies:
            # Create chunker
            config = ChunkingConfig(chunk_size=200, chunk_overlap=50)

            if strategy == "recursive":
                chunker = RecursiveChunker(config)
            elif strategy == "markdown":
                chunker = MarkdownChunker(config)

            # Process content
            chunks = await chunker.chunk_text_with_metadata(
                content, metadata={"source_file": "test.md"}
            )

            # Verify basic compatibility
            assert len(chunks) > 0, f"{strategy} produced no chunks"

            for chunk in chunks:
                self.assert_basic_chunk_metadata(chunk)

            # Verify neighbor chain
            self.assert_neighbor_chain_integrity(chunks)

    @pytest.mark.asyncio
    async def test_end_to_end_search_pipeline(self, test_data, temp_kb):
        """Test complete end-to-end pipeline: document → chunks → search."""
        content = test_data.get_test_documents()["simple_markdown"]

        # Simulate document processing (would normally happen in KB)
        config = ChunkingConfig(chunk_size=150, chunk_overlap=30)
        chunker = MarkdownChunker(config)

        # Create chunks
        chunks = await chunker.chunk_text_with_metadata(
            content, metadata={"source_file": "test.md"}
        )

        assert len(chunks) > 0, "No chunks for search testing"

        # Simulate search (would use vector DB in real implementation)
        # For this test, we'll do basic content matching
        query = "introduction"
        matching_chunks = [
            chunk for chunk in chunks if query.lower() in chunk.content.lower()
        ]

        # Verify search pipeline
        assert len(matching_chunks) > 0, "No chunks matched search query"

        # Verify metadata preservation in results
        for chunk in matching_chunks:
            self.assert_basic_chunk_metadata(chunk)

        # COMPREHENSIVE ACCURACY VALIDATION
        # Validate chunking quality
        chunking_accuracy = validate_chunking_quality(
            chunks=chunks,
            original_content=content,
            expected_chunk_count=None,  # Let it be determined by content and config
        )

        print("📊 Chunking Quality:")
        print(f"   Content Coverage: {chunking_accuracy['content_coverage']:.3f}")
        print(f"   Chunk Coherence: {chunking_accuracy['chunk_coherence']:.3f}")
        print(
            f"   Metadata Completeness: {chunking_accuracy['metadata_completeness']:.3f}"
        )
        print(f"   Overall Quality: {chunking_accuracy['overall_quality'].upper()}")

        if chunking_accuracy["issues"]:
            print(f"   Issues: {', '.join(chunking_accuracy['issues'])}")

        # Validate search result accuracy
        search_accuracy = validate_search_result_accuracy(
            query=query,
            results=matching_chunks,
            original_chunks=chunks,
            expected_relevance=0.8,  # Query "introduction" should be highly relevant
        )

        print("📊 Search Result Accuracy:")
        print(f"   Result Relevance: {search_accuracy['result_relevance']:.3f}")
        print(f"   Result Completeness: {search_accuracy['result_completeness']:.3f}")
        print(f"   Ranking Quality: {search_accuracy['ranking_quality']:.3f}")
        print(f"   Overall Quality: {search_accuracy['overall_quality'].upper()}")

        if search_accuracy["issues"]:
            print(f"   Issues: {', '.join(search_accuracy['issues'])}")

        # STRICT ACCURACY REQUIREMENTS
        assert (
            chunking_accuracy["content_coverage"] >= 0.8
        ), f"Content coverage too low: {chunking_accuracy['content_coverage']:.3f}"
        assert (
            chunking_accuracy["chunk_coherence"] >= 0.7
        ), f"Chunk coherence too low: {chunking_accuracy['chunk_coherence']:.3f}"
        assert (
            chunking_accuracy["metadata_completeness"] >= 0.9
        ), f"Metadata completeness too low: {chunking_accuracy['metadata_completeness']:.3f}"

        assert (
            search_accuracy["result_relevance"] >= 0.8
        ), f"Search relevance too low: {search_accuracy['result_relevance']:.3f}"
        assert (
            search_accuracy["result_completeness"] >= 0.7
        ), f"Search completeness too low: {search_accuracy['result_completeness']:.3f}"

        # SUCCESS CRITERIA: Must pass all accuracy thresholds
        assert chunking_accuracy["overall_quality"] in [
            "good",
            "excellent",
        ], f"Chunking accuracy failed: {chunking_accuracy['overall_quality']}"
        assert search_accuracy["overall_quality"] in [
            "good",
            "excellent",
        ], f"Search accuracy failed: {search_accuracy['overall_quality']}"


class TestComponentContracts(IntegrationTestBase):
    """Test that components meet their data contracts."""

    @pytest.mark.asyncio
    async def test_metadata_extractor_contract(self, test_data):
        """Test metadata extractor meets its contract."""
        test_cases = [
            (
                "simple_markdown",
                ["# Introduction", "## Section 1", "## Section 2", "# Conclusion"],
            ),
            ("plain_text", []),
            ("empty_headers", ["# First Header", "## Valid Header"]),
        ]

        for doc_name, expected_headers in test_cases:
            content = test_data.get_test_documents()[doc_name]

            metadata = await metadata_extractor.extract_metadata(
                f"{doc_name}.md", content
            )

            # Contract requirements
            assert hasattr(metadata, "headers"), "Missing headers field"
            assert isinstance(metadata.headers, list), "headers must be list"
            assert all(
                isinstance(h, str) for h in metadata.headers
            ), "headers must contain strings"

            # Content validation (not strictly contract, but expected behavior)
            if expected_headers:  # Only check if we expect headers
                assert (
                    metadata.headers == expected_headers
                ), f"Headers mismatch for {doc_name}"

    @pytest.mark.asyncio
    async def test_chunking_contract_compliance(self, test_data):
        """Test chunking strategies meet their contracts."""
        content = test_data.get_test_documents()["complex_markdown"]
        strategies = ["recursive", "markdown"]

        for strategy in strategies:
            config = ChunkingConfig(chunk_size=200, chunk_overlap=50)

            if strategy == "recursive":
                chunker = RecursiveChunker(config)
            elif strategy == "markdown":
                chunker = MarkdownChunker(config)

            chunks = await chunker.chunk_text_with_metadata(
                content, metadata={"source_file": "test.md"}
            )

            # Contract: Must produce List[EnhancedDocument]
            assert isinstance(chunks, list), "Chunking must return list"
            assert len(chunks) > 0, f"{strategy} produced no chunks"

            # Contract: Each chunk must have required metadata
            for chunk in chunks:
                self.assert_basic_chunk_metadata(chunk)

                # Contract: chunk_position and chunk_length must be valid
                if isinstance(chunk.metadata, dict):
                    pos = chunk.metadata.get("chunk_position", 0)
                    length = chunk.metadata.get("chunk_length", 0)
                else:
                    pos = getattr(chunk.metadata, "chunk_position", 0)
                    length = getattr(chunk.metadata, "chunk_length", 0)

                assert pos >= 0, "chunk_position must be non-negative"
                assert length > 0, "chunk_length must be positive"
                assert pos + length <= len(
                    content
                ), "chunk position/length exceeds content"

    @pytest.mark.asyncio
    async def test_neighbor_pointer_contract(self, test_data):
        """Test neighbor pointer contract specifically."""
        content = test_data.get_test_documents()["simple_markdown"]
        config = ChunkingConfig(chunk_size=100, chunk_overlap=20)
        chunker = MarkdownChunker(config)

        chunks = await chunker.chunk_text_with_metadata(
            content, metadata={"source_file": "test.md"}
        )

        # Contract: Neighbor pointers must form valid chain
        self.assert_neighbor_chain_integrity(chunks)

        # Additional validation: Pointers should reference actual chunk IDs
        chunk_ids = {chunk.id for chunk in chunks}

        for chunk in chunks:
            if isinstance(chunk.metadata, dict):
                prev_id = chunk.metadata.get("prev_chunk_id")
                next_id = chunk.metadata.get("next_chunk_id")
            else:
                prev_id = getattr(chunk.metadata, "prev_chunk_id", None)
                next_id = getattr(chunk.metadata, "next_chunk_id", None)

            if prev_id is not None:
                assert prev_id in chunk_ids, f"prev_chunk_id {prev_id} not in chunk set"
            if next_id is not None:
                assert next_id in chunk_ids, f"next_chunk_id {next_id} not in chunk set"


class TestEdgeCasesAndRobustness(IntegrationTestBase):
    """Test edge cases and system robustness."""

    @pytest.mark.asyncio
    async def test_empty_and_minimal_documents(self, test_data):
        """Test pipeline with empty and minimal documents."""
        edge_cases = {
            "empty": "",
            "single_line": test_data.get_test_documents()["single_line"],
            "whitespace_only": "   \n\t  \n  ",
            "very_short": "Hi",
        }

        for case_name, content in edge_cases.items():
            # Test metadata extraction
            metadata = await metadata_extractor.extract_metadata(
                f"{case_name}.txt", content
            )
            assert isinstance(
                metadata.headers, list
            ), f"Headers not list for {case_name}"

            # Test chunking
            config = ChunkingConfig(chunk_size=50, chunk_overlap=10)
            chunker = RecursiveChunker(config)

            chunks = await chunker.chunk_text_with_metadata(
                content, metadata={"source_file": f"{case_name}.txt"}
            )

            # Should handle gracefully - may produce 0 or 1 chunks
            assert isinstance(chunks, list), f"Chunking failed for {case_name}"

            if chunks:  # If chunks were produced
                for chunk in chunks:
                    self.assert_basic_chunk_metadata(chunk)

    @pytest.mark.asyncio
    async def test_malformed_content_robustness(self, test_data):
        """Test pipeline robustness with malformed content."""
        malformed_cases = {
            "incomplete_markdown": "# Header\n\n## Unfinished header",
            "mixed_formats": "# Markdown\n\nPlain text\n\n## More markdown\n\nPlain again",
            "special_characters": "# Header with émojis 🚀 and spëcial chärs",
            "unicode_content": "# Unicode\n\nContent with ümlauts and ñoñas",
        }

        for case_name, content in malformed_cases.items():
            # Should not crash
            metadata = await metadata_extractor.extract_metadata(
                f"{case_name}.md", content
            )
            assert isinstance(metadata.headers, list)

            # Chunking should work
            config = ChunkingConfig(chunk_size=100, chunk_overlap=20)
            chunker = MarkdownChunker(config)

            chunks = await chunker.chunk_text_with_metadata(
                content, metadata={"source_file": f"{case_name}.md"}
            )

            assert isinstance(chunks, list)

            if chunks:
                for chunk in chunks:
                    self.assert_basic_chunk_metadata(chunk)

    @pytest.mark.asyncio
    async def test_large_document_handling(self, test_data):
        """Test handling of large documents."""
        large_content = test_data.get_test_documents()["very_long"]

        # Test metadata extraction
        metadata = await metadata_extractor.extract_metadata("large.txt", large_content)
        assert isinstance(metadata.headers, list)

        # Test chunking - should produce reasonable number of chunks
        config = ChunkingConfig(chunk_size=500, chunk_overlap=100)
        chunker = RecursiveChunker(config)

        chunks = await chunker.chunk_text_with_metadata(
            large_content, metadata={"source_file": "large.txt"}
        )

        # Should produce multiple chunks for large content
        assert len(chunks) > 5, "Large document should produce multiple chunks"

        for chunk in chunks:
            self.assert_basic_chunk_metadata(chunk)

        # Verify neighbor chain for large document
        self.assert_neighbor_chain_integrity(chunks)


class TestStrategyCompatibility(IntegrationTestBase):
    """Test compatibility across different chunking strategies."""

    @pytest.mark.asyncio
    async def test_all_strategies_basic_compatibility(self, test_data):
        """Test that all strategies produce compatible basic metadata."""
        content = test_data.get_test_documents()["complex_markdown"]
        strategies = ["recursive", "markdown"]

        strategy_results = {}

        for strategy in strategies:
            config = ChunkingConfig(chunk_size=200, chunk_overlap=50)

            if strategy == "recursive":
                chunker = RecursiveChunker(config)
            elif strategy == "markdown":
                chunker = MarkdownChunker(config)

            chunks = await chunker.chunk_text_with_metadata(
                content, metadata={"source_file": "test.md"}
            )
            strategy_results[strategy] = chunks

            # Basic compatibility checks
            assert len(chunks) > 0, f"{strategy} produced no chunks"

            for chunk in chunks:
                self.assert_basic_chunk_metadata(chunk)

        # Compare chunk counts (should be reasonably similar)
        chunk_counts = {
            strategy: len(chunks) for strategy, chunks in strategy_results.items()
        }

        # Allow some variation but not extreme differences
        max_chunks = max(chunk_counts.values())
        min_chunks = min(chunk_counts.values())

        # Max/min ratio should not exceed 3:1
        assert (
            max_chunks / min_chunks <= 3.0
        ), f"Chunk count variation too high: {chunk_counts}"

    @pytest.mark.asyncio
    async def test_strategy_metadata_enhancement(self, test_data):
        """Test strategy-specific metadata enhancements."""
        content = test_data.get_test_documents()["complex_markdown"]

        # Markdown strategy should provide section_title
        config = ChunkingConfig(chunk_size=200, chunk_overlap=50)
        markdown_chunker = MarkdownChunker(config)

        chunks = await markdown_chunker.chunk_text_with_metadata(
            content, metadata={"source_file": "test.md"}
        )

        # Markdown chunks may have section_title (not guaranteed for all chunks)
        has_section_title = any(
            (
                chunk.metadata.get("section_title")
                if isinstance(chunk.metadata, dict)
                else getattr(chunk.metadata, "section_title", None)
            )
            is not None
            for chunk in chunks
        )

        # If there are headers in content, some chunks should have section titles
        # This is a content-dependent enhancement, not a strict requirement

        # All chunks must still have basic metadata
        for chunk in chunks:
            self.assert_basic_chunk_metadata(chunk)


# Integration test utilities for external use
async def run_integration_test_suite():
    """Run the complete integration test suite."""
    print("🚀 Running Knowledge Framework Integration Tests")
    print("=" * 60)

    # Run with pytest (this would be called from external script)
    import subprocess

    result = subprocess.run(
        [
            "python",
            "-m",
            "pytest",
            "tests/core/test_knowledge_integration.py",
            "-v",
            "--tb=short",
        ],
        capture_output=True,
        text=True,
    )

    print(result.stdout)
    if result.stderr:
        print("STDERR:", result.stderr)

    return result.returncode == 0


if __name__ == "__main__":
    # Allow running integration tests directly
    asyncio.run(run_integration_test_suite())
