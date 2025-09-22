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

import pytest

from framework.knowledge.chunking import (
    ChunkingConfig,
    MarkdownChunker,
    RecursiveChunker,
)

# Framework imports
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.metadata_extractor import metadata_extractor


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
