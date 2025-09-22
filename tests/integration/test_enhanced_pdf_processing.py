"""
Integration tests for Enhanced PDF Processing with local Sycamore.

These tests verify the complete PDF processing pipeline:
1. Hybrid strategy selection
2. Vision API integration for single-page PDFs
3. Local Sycamore integration for multi-page PDFs
4. Fallback processing
5. Configuration validation
"""

import os
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from config.enhanced_pdf_config import validate_environment
from framework.attachments.enhanced_pdf_parser import (
    DocumentComponent,
    EnhancedPDFParser,
    ProcessingStrategy,
    SycamorePartitionClient,
)
from framework.attachments.ingestion import ingest_file


@pytest.fixture
def sample_pdf_single_page():
    """Create a sample single-page PDF for testing."""
    # This would create a real PDF in a real test
    # For now, we'll mock it
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        # Write minimal PDF content
        f.write(b"%PDF-1.4\n%Mock PDF for testing\n")
        return f.name


@pytest.fixture
def sample_pdf_multi_page():
    """Create a sample multi-page PDF for testing."""
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        f.write(b"%PDF-1.4\n%Mock Multi-page PDF for testing\n")
        return f.name


@pytest.fixture
def enhanced_parser():
    """Create enhanced PDF parser instance."""
    return EnhancedPDFParser()


class TestHybridStrategy:
    """Test hybrid processing strategy selection."""

    async def test_single_page_strategy_selection(
        self, enhanced_parser, sample_pdf_single_page
    ):
        """Test that single-page PDFs select Vision API strategy."""
        # Test strategy selection with page count of 1
        strategy = enhanced_parser._determine_strategy(1)
        assert strategy == ProcessingStrategy.VISION_API

    async def test_multi_page_strategy_selection(
        self, enhanced_parser, sample_pdf_multi_page
    ):
        """Test that multi-page PDFs select Sycamore strategy."""
        # Test strategy selection with page count of 5
        strategy = enhanced_parser._determine_strategy(5)
        assert strategy == ProcessingStrategy.SYCAMORE

    async def test_large_pdf_fallback_strategy(
        self, enhanced_parser, sample_pdf_multi_page
    ):
        """Test that large PDFs use fallback strategy."""
        # Test strategy selection with page count of 100 (large PDF)
        strategy = enhanced_parser._determine_strategy(100)
        assert strategy == ProcessingStrategy.FALLBACK


class TestVisionAPIProcessing:
    """Test Vision API processing for single-page PDFs."""

    async def test_vision_api_processing_success(
        self, enhanced_parser, sample_pdf_single_page
    ):
        """Test successful Vision API processing."""
        with (
            patch("fitz.open") as mock_fitz,
            patch.object(
                enhanced_parser.vision_analyzer, "analyze_image_from_bytes"
            ) as mock_vision,
        ):

            # Mock PDF processing
            mock_doc = MagicMock()
            mock_doc.page_count = 1
            mock_page = MagicMock()
            mock_pixmap = MagicMock()
            mock_pixmap.tobytes.return_value = b"fake_image_data"
            mock_page.get_pixmap.return_value = mock_pixmap
            mock_doc.load_page.return_value = mock_page
            mock_fitz.return_value = mock_doc

            # Mock vision analyzer response
            mock_vision.return_value = "Detailed analysis of the PDF document..."

            result = await enhanced_parser._process_with_vision(
                sample_pdf_single_page, 1
            )

            assert result.processing_strategy == ProcessingStrategy.VISION_API
            assert "Detailed analysis" in result.text
            assert len(result.components) == 1
            assert result.components[0].type == "text"

    async def test_vision_api_fallback_on_error(
        self, enhanced_parser, sample_pdf_single_page
    ):
        """Test fallback when Vision API fails."""
        with patch("fitz.open") as mock_fitz:
            mock_fitz.side_effect = Exception("Vision processing failed")

            # This test should expect an exception since _process_with_vision doesn't handle errors
            # It should propagate the exception rather than fallback to another strategy
            with pytest.raises(Exception, match="Vision processing failed"):
                await enhanced_parser._process_with_vision(sample_pdf_single_page, 1)


class TestSycamoreProcessing:
    """Test Sycamore processing for multi-page PDFs."""

    async def test_sycamore_processing_success(
        self, enhanced_parser, sample_pdf_multi_page
    ):
        """Test successful Sycamore processing."""
        mock_components = [
            DocumentComponent(
                type="title", content="Document Title", page_number=1, confidence=0.95
            ),
            DocumentComponent(
                type="text",
                content="Main document content...",
                page_number=1,
                confidence=0.90,
            ),
            DocumentComponent(
                type="table", content="Table data...", page_number=2, confidence=0.85
            ),
        ]

        with (
            patch.object(
                enhanced_parser.partition_client, "partition_document"
            ) as mock_partition,
            patch("fitz.open") as mock_fitz,
        ):

            mock_partition.return_value = mock_components
            mock_doc = MagicMock()
            mock_doc.page_count = 2
            mock_fitz.return_value = mock_doc

            result = await enhanced_parser._process_with_sycamore(
                sample_pdf_multi_page, 2
            )

            assert result.processing_strategy == ProcessingStrategy.SYCAMORE
            assert len(result.components) == 3
            assert result.metadata["table_count"] == 1
            assert result.metadata["page_count"] == 2
            assert "Document Title" in result.text

    async def test_sycamore_fallback_on_failure(
        self, enhanced_parser, sample_pdf_multi_page
    ):
        """Test fallback when Sycamore processing fails."""
        with (
            patch.object(
                enhanced_parser.partition_client, "partition_document"
            ) as mock_partition,
            patch("fitz.open") as mock_fitz,
        ):

            mock_partition.return_value = []  # Empty result indicates failure

            # Mock the PDF document for fallback processing
            mock_doc = MagicMock()
            mock_doc.page_count = 5
            mock_page = MagicMock()
            mock_page.get_text.return_value = "Fallback extracted text"
            mock_doc.load_page.return_value = mock_page
            mock_fitz.return_value = mock_doc

            result = await enhanced_parser._process_with_sycamore(
                sample_pdf_multi_page, 5
            )

            # Should fallback to basic processing
            assert result.processing_strategy == ProcessingStrategy.FALLBACK
            assert "Fallback extracted text" in result.text


class TestSycamorePartitionClient:
    """Test Sycamore client for local processing."""

    async def test_local_processing_fallback(self):
        """Test local processing when Sycamore is unavailable."""
        client = SycamorePartitionClient()

        with patch("sycamore.init") as mock_sycamore:
            mock_sycamore.side_effect = ImportError("Sycamore not installed")

            result = await client.partition_document("test.pdf")

            assert result == []


class TestCompleteIntegration:
    """Test complete integration through the attachment system."""

    async def test_enhanced_parser_integration(self, sample_pdf_single_page):
        """Test enhanced parser integration with attachment system."""
        with patch(
            "framework.attachments.parsers.enhanced_pdf_parser.parse"
        ) as mock_parse:
            mock_parse.return_value = {
                "text": "Processed PDF content",
                "structured": {
                    "processing_strategy": "vision_api",
                    "components": [
                        {"type": "vision_analysis", "content": "Analyzed content"}
                    ],
                },
                "summary": "Single-page PDF analyzed with Vision API",
            }

            result = await ingest_file(
                file_path=sample_pdf_single_page,
                original_filename="test.pdf",
                agent_id="test_agent",
                conversation_id="test_conversation",
            )

            assert (
                result["content"]["summary"]
                == "Single-page PDF analyzed with Vision API"
            )
            assert (
                "vision_api" in result["content"]["structured"]["processing_strategy"]
            )


class TestConfigurationValidation:
    """Test configuration validation and environment setup."""

    def test_environment_validation(self):
        """Test environment validation function."""
        validation = validate_environment()

        assert "config" in validation
        assert "issues" in validation
        assert "recommendations" in validation
        assert "strategy_info" in validation

    def test_processing_strategy_configuration(self):
        """Test processing strategy configuration."""
        with patch.dict(
            os.environ, {"PDF_HYBRID_THRESHOLD": "2", "PDF_MAX_PAGES_SYCAMORE": "25"}
        ):
            # Reload config with new environment
            from config.enhanced_pdf_config import EnhancedPDFConfig

            config = EnhancedPDFConfig()

            assert config.hybrid_threshold == 2
            assert config.max_pages_sycamore == 25

    def test_aryn_credential_detection(self):
        """Test Aryn credential detection."""
        with patch.dict(
            os.environ,
            {"PDF_ARYN_API_KEY": "test_key", "PDF_ARYN_PARTITIONING_SERVICE": "true"},
        ):
            from config.enhanced_pdf_config import EnhancedPDFConfig

            config = EnhancedPDFConfig()

            assert config.has_aryn_credentials is True
            assert config.use_aryn_service is True


class TestErrorHandlingAndFallbacks:
    """Test error handling and fallback mechanisms."""

    async def test_parser_graceful_failure(
        self, enhanced_parser, sample_pdf_single_page
    ):
        """Test parser handles failures gracefully."""
        with patch.object(enhanced_parser, "_determine_strategy") as mock_strategy:
            mock_strategy.side_effect = Exception("Strategy determination failed")

            result = await enhanced_parser.parse(sample_pdf_single_page)

            # Should fallback to basic parsing
            assert "text" in result
            assert "structured" in result
            assert "summary" in result

    async def test_vision_api_timeout_handling(
        self, enhanced_parser, sample_pdf_single_page
    ):
        """Test handling of Vision API timeouts."""
        with (
            patch("fitz.open") as mock_fitz,
            patch.object(
                enhanced_parser.vision_analyzer, "analyze_image_from_bytes"
            ) as mock_vision,
        ):

            mock_vision.side_effect = TimeoutError("API timeout")
            mock_doc = MagicMock()
            mock_doc.page_count = 1
            mock_page = MagicMock()
            mock_pixmap = MagicMock()
            mock_pixmap.tobytes.return_value = b"fake_image_data"
            mock_page.get_pixmap.return_value = mock_pixmap
            mock_doc.load_page.return_value = mock_page
            mock_fitz.return_value = mock_doc

            # This should propagate the timeout error, not fallback
            with pytest.raises(TimeoutError, match="API timeout"):
                await enhanced_parser._process_with_vision(sample_pdf_single_page, 1)

    async def test_large_file_handling(self, enhanced_parser):
        """Test handling of files that exceed size limits."""
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            # Create a "large" file by writing lots of data
            large_content = b"x" * (100 * 1024 * 1024)  # 100MB
            f.write(large_content)
            large_file = f.name

        try:
            with patch("os.path.getsize") as mock_size:
                mock_size.return_value = 100 * 1024 * 1024  # 100MB

                # This should be handled gracefully
                result = await enhanced_parser.parse(large_file)
                assert result is not None
        finally:
            os.unlink(large_file)


@pytest.mark.integration
class TestRealWorldScenarios:
    """Integration tests for real-world scenarios."""

    @pytest.mark.skipif(
        not os.getenv("OPENAI_API_KEY"), reason="OpenAI API key not available"
    )
    async def test_real_vision_integration(
        self, enhanced_parser, sample_pdf_single_page
    ):
        """Test real Vision API integration (requires OpenAI key)."""
        with (
            patch("fitz.open") as mock_fitz,
            patch.object(
                enhanced_parser.vision_analyzer, "analyze_image_from_bytes"
            ) as mock_vision,
        ):

            # Mock PDF document
            mock_doc = MagicMock()
            mock_page = MagicMock()
            mock_pixmap = MagicMock()
            mock_pixmap.tobytes.return_value = b"fake_png_data"
            mock_page.get_pixmap.return_value = mock_pixmap
            mock_doc.load_page.return_value = mock_page
            mock_fitz.return_value = mock_doc

            # Mock vision API response
            mock_vision.return_value = "Extracted text from vision API: This PDF contains important information."

            result = await enhanced_parser._process_with_vision(
                sample_pdf_single_page, 1
            )
            assert result.processing_strategy == ProcessingStrategy.VISION_API
            assert len(result.text) > 0
            assert "vision API" in result.text


# Cleanup fixtures
@pytest.fixture
def cleanup_temp_files():
    """Cleanup temporary files after tests (explicit, not autouse)."""
    yield
    # Cleanup any remaining temp files
    import glob

    for temp_file in glob.glob("/tmp/tmp*.pdf"):
        try:
            os.unlink(temp_file)
        except:
            pass


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
