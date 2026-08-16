"""
Tests for the enhanced chunking system.
"""

import os
import tempfile

import pytest

from framework.knowledge.base import Document
from framework.knowledge.chunking import (
    ChunkingConfig,
    ChunkingOverrides,
    ChunkingStrategy,
    EnhancedDocument,
    LengthFunction,
    RecursiveChunker,
    TokenAwareChunker,
)
from framework.knowledge.sources.file import FileKnowledgeSource

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.critical,
    pytest.mark.mock_only,
    pytest.mark.slow,
]


@pytest.fixture
def sample_text():
    """Sample text for testing."""
    return """
# Introduction to Machine Learning

Machine learning is a subset of artificial intelligence that enables computers to learn and make decisions from data
without being explicitly programmed for every task.

## Types of Machine Learning

### Supervised Learning
Supervised learning uses labeled training data to learn a mapping from inputs to outputs. Common examples include:
- Classification: Predicting categories or classes
- Regression: Predicting continuous numerical values

### Unsupervised Learning
Unsupervised learning finds patterns in data without labeled examples. This includes:
- Clustering: Grouping similar data points
- Dimensionality reduction: Simplifying data while preserving important features

### Reinforcement Learning
Reinforcement learning learns through interaction with an environment, receiving rewards or penalties for actions taken.

## Applications
Machine learning has numerous applications across industries:
- Healthcare: Disease diagnosis and drug discovery
- Finance: Fraud detection and algorithmic trading
- Technology: Recommendation systems and natural language processing
- Transportation: Autonomous vehicles and route optimization

## Conclusion
Machine learning continues to evolve and transform how we approach complex problems across many domains.
"""


@pytest.fixture
def basic_config():
    """Basic chunking configuration for testing."""
    return ChunkingConfig(
        strategy=ChunkingStrategy.RECURSIVE,
        chunk_size=500,
        chunk_overlap=50,
        length_function=LengthFunction.CHARACTER,
    )


@pytest.fixture
def token_aware_config():
    """Token-aware chunking configuration."""
    return ChunkingConfig(
        strategy=ChunkingStrategy.TOKEN,
        chunk_size=200,
        chunk_overlap=30,
        length_function=LengthFunction.TOKEN,
        min_tokens_per_chunk=25,
        max_tokens_per_chunk=300,
    )


class TestRecursiveChunker:
    """Tests for RecursiveChunker."""

    def test_basic_chunking(self, basic_config, sample_text):
        """Test basic recursive chunking."""
        chunker = RecursiveChunker(basic_config)
        chunks = chunker.chunk_text(sample_text)

        assert len(chunks) > 1
        assert all(isinstance(chunk, EnhancedDocument) for chunk in chunks)
        assert all(len(chunk.content) <= basic_config.chunk_size + 100 for chunk in chunks)  # Allow some tolerance

    def test_chunk_counts(self, basic_config, sample_text):
        """Test chunk token and character counts."""
        chunker = RecursiveChunker(basic_config)
        chunks = chunker.chunk_text(sample_text)

        for chunk in chunks:
            assert chunk.character_count is not None
            assert chunk.character_count > 0

    def test_metadata_preservation(self, basic_config, sample_text):
        """Test metadata preservation and enhancement."""
        chunker = RecursiveChunker(basic_config)
        metadata = {"source_file": "test.txt", "author": "test"}
        chunks = chunker.chunk_text(sample_text, metadata)

        for chunk in chunks:
            assert chunk.metadata["source_file"] == "test.txt"
            assert chunk.metadata["author"] == "test"
            assert "chunk_strategy" in chunk.metadata
            assert "chunk_index" in chunk.metadata


class TestTokenAwareChunker:
    """Tests for TokenAwareChunker."""

    def test_token_counting(self, token_aware_config, sample_text):
        """Test token-aware chunking."""
        chunker = TokenAwareChunker(token_aware_config)
        chunks = chunker.chunk_text(sample_text)

        # Verify the token ceiling is respected
        assert chunks
        for chunk in chunks:
            if chunk.token_count:
                assert chunk.token_count <= token_aware_config.max_tokens_per_chunk

    def test_fallback_without_tokenizer(self, sample_text):
        """Test fallback when tokenizer is not available."""
        config = ChunkingConfig(
            strategy=ChunkingStrategy.TOKEN,
            encoding_name="invalid_encoding",  # This should fail
        )
        chunker = TokenAwareChunker(config)
        chunks = chunker.chunk_text(sample_text)

        # Should still produce chunks even without tokenizer
        assert len(chunks) > 0


class TestQualityMetrics:
    """Tests for chunk quality metrics."""

    def test_token_counting(self, basic_config):
        """Test token counting via cached _count_tokens."""
        chunker = RecursiveChunker(basic_config)
        test_text = "This is a test sentence. This is another test sentence!"

        count = chunker._count_tokens(test_text)
        assert count > 0
        # Second call should hit cache
        count2 = chunker._count_tokens(test_text)
        assert count == count2


class TestFileKnowledgeSourceIntegration:
    """Integration tests with FileKnowledgeSource."""

    @pytest.mark.asyncio
    async def test_file_source_with_enhanced_chunking(self, basic_config, sample_text):
        """Test FileKnowledgeSource with enhanced chunking."""
        # Create temporary file
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write(sample_text)
            temp_file = f.name

        try:
            # Create file source with enhanced chunking
            source = FileKnowledgeSource(
                paths=[temp_file], chunking_overrides=ChunkingOverrides(chunk_size=100, overlap=10)
            )

            # Load documents
            documents = []
            async for doc in source.load():
                documents.append(doc)

            # Verify results
            assert len(documents) > 1
            assert all(isinstance(doc, Document) for doc in documents)
            assert all("chunk_strategy" in doc.metadata for doc in documents)

        finally:
            # Cleanup
            os.unlink(temp_file)

    @pytest.mark.asyncio
    async def test_document_type_detection(self, sample_text):
        """Test automatic document type detection for different file extensions."""
        test_cases = [(".txt", "recursive"), (".md", "markdown")]

        for ext, expected_strategy in test_cases:
            with tempfile.NamedTemporaryFile(mode="w", suffix=ext, delete=False) as f:
                f.write(sample_text)
                temp_file = f.name

            try:
                source = FileKnowledgeSource(
                    paths=[temp_file], chunking_overrides=ChunkingOverrides(chunk_size=1200, overlap=0.15)
                )
                async for doc in source.load():
                    # Verify document was produced with per-file strategy metadata
                    assert doc.content, f"Empty content for {ext}"
                    assert doc.metadata["chunking_strategy"] == expected_strategy
                    break
            finally:
                os.unlink(temp_file)


class TestOverlapStrategies:
    """Tests for different overlap strategies.

    The overlap field uses auto-detection:
    - If overlap < 1.0: Treat as percentage (0.15 = 15% of chunk_size)
    - If overlap >= 1.0: Treat as absolute character/token count
    """

    def test_percentage_overlap(self):
        """Test percentage-based overlap (overlap < 1.0)."""
        config = ChunkingConfig(
            overlap=0.2,  # 20% overlap
            chunk_size=500,
        )
        chunker = RecursiveChunker(config)
        overlap = chunker._calculate_overlap(500)
        assert overlap == 100  # 20% of 500

    def test_fixed_overlap(self):
        """Test fixed/absolute overlap (overlap >= 1.0)."""
        config = ChunkingConfig(overlap=150, chunk_size=500)  # 150 chars fixed
        chunker = RecursiveChunker(config)
        overlap = chunker._calculate_overlap(500)
        assert overlap == 150


class TestEdgeCases:
    """Tests for edge cases and error handling."""

    def test_empty_text(self, basic_config):
        """Test handling of empty text."""
        chunker = RecursiveChunker(basic_config)
        chunks = chunker.chunk_text("")
        assert len(chunks) == 0

    def test_very_short_text(self, basic_config):
        """Very short text is kept as a single chunk, never silently discarded."""
        chunker = RecursiveChunker(basic_config)
        chunks = chunker.chunk_text("Short text.")

        assert [chunk.content for chunk in chunks] == ["Short text."]

    def test_very_long_single_sentence(self, basic_config):
        """Test handling of very long single sentence."""
        long_text = "This is a very long sentence that goes on and on " * 100
        chunker = RecursiveChunker(basic_config)
        chunks = chunker.chunk_text(long_text)

        assert len(chunks) > 1  # Should be split despite being one sentence


if __name__ == "__main__":
    pytest.main([__file__])
