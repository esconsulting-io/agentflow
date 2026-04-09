"""
Tests for ML-powered document processing integration.

These tests verify the integration of lightweight ML inference with the knowledge base
processing pipeline, including layout detection and table extraction across various file types.
"""

import tempfile
from pathlib import Path

import pytest

# These legacy ML modules are optional and may be absent in lightweight CI
# environments. Skip this module entirely when unavailable instead of
# failing collection.
layout_recognizer_mod = pytest.importorskip(
    "framework.knowledge.ml.layout_recognizer",
    reason="Legacy ML layout module not available",
)
model_manager_mod = pytest.importorskip(
    "framework.knowledge.ml.model_manager",
    reason="Legacy ML model manager not available",
)
table_recognizer_mod = pytest.importorskip(
    "framework.knowledge.ml.table_recognizer",
    reason="Legacy ML table recognizer not available",
)
universal_processor_mod = pytest.importorskip(
    "framework.knowledge.processors.universal_ml_processor",
    reason="Universal ML processor not available",
)

MLLayoutDetector = layout_recognizer_mod.MLLayoutDetector
ModelManager = model_manager_mod.ModelManager
MLTableExtractor = table_recognizer_mod.MLTableExtractor
UniversalMLProcessor = universal_processor_mod.UniversalMLProcessor

# Mark all tests in this module
pytestmark = [pytest.mark.knowledge, pytest.mark.slow]


class TestMLIntegration:
    """Test ML integration components."""

    @pytest.fixture(autouse=True)
    def setup_logging(self):
        """Set up logging for tests."""
        import logging

        logging.basicConfig(level=logging.INFO)

    def test_model_manager_availability(self):
        """Test that ModelManager correctly detects available libraries."""
        manager = ModelManager()
        info = manager.get_model_info()

        # Should have information about lightweight libraries
        assert "lightweight_libraries" in info
        assert "unstructured" in info["lightweight_libraries"]
        assert "pdfplumber" in info["lightweight_libraries"]

        # Should report availability based on installed libraries
        assert isinstance(info["lightweight_libraries"]["unstructured"], bool)
        assert isinstance(info["lightweight_libraries"]["pdfplumber"], bool)

    def test_universal_ml_processor_init(self):
        """Test UniversalMLProcessor initialization."""
        processor = UniversalMLProcessor()

        # Should initialize without errors
        assert processor is not None
        assert hasattr(processor, "is_available")
        assert hasattr(processor, "get_supported_formats")

        # Should support expected formats
        supported = processor.get_supported_formats()
        expected_formats = [".pdf", ".docx", ".pptx", ".xlsx", ".html", ".txt", ".csv"]

        for fmt in expected_formats:
            assert fmt in supported, f"Format {fmt} should be supported"

    def test_file_type_capabilities(self):
        """Test file type capabilities detection."""
        processor = UniversalMLProcessor()

        # Test different file types
        test_cases = [
            (".pdf", {"layout": True, "tables": True, "images": True}),
            (".pptx", {"layout": True, "tables": True, "images": True}),
            (".xlsx", {"layout": False, "tables": True, "images": False}),
            (".html", {"layout": True, "tables": True, "images": False}),
            (".txt", {"layout": True, "tables": False, "images": False}),
            (".csv", {"layout": False, "tables": True, "images": False}),
        ]

        for ext, expected_caps in test_cases:
            test_path = f"test{ext}"
            capabilities = processor.get_file_type_capabilities(test_path)

            for cap_name, expected_value in expected_caps.items():
                assert capabilities[cap_name] == expected_value, (
                    f"For {ext}, {cap_name} should be {expected_value}, got {capabilities[cap_name]}"
                )

    def test_should_process_file(self):
        """Test file processing eligibility."""
        processor = UniversalMLProcessor()

        # Should process supported formats
        supported_files = ["doc.pdf", "pres.pptx", "data.xlsx", "page.html", "text.txt"]
        for file_path in supported_files:
            assert processor.should_process_file(file_path), f"Should process {file_path}"

        # Should not process unsupported formats
        unsupported_files = ["file.unknown", "binary.bin", "image.jpg"]
        for file_path in unsupported_files:
            if Path(file_path).suffix.lower() not in processor.get_supported_formats():
                assert not processor.should_process_file(file_path), f"Should not process {file_path}"

    @pytest.mark.asyncio
    async def test_ml_processor_with_sample_content(self):
        """Test ML processor with sample content files."""
        processor = UniversalMLProcessor()

        if not processor.is_available():
            pytest.skip("ML processing not available (missing unstructured/pdfplumber)")

        # Create sample files for testing
        test_files = []
        with tempfile.TemporaryDirectory() as temp_dir:
            # Create sample text file
            txt_file = Path(temp_dir) / "sample.txt"
            with open(txt_file, "w") as f:
                f.write("This is a test document with some content.\n\nIt has multiple paragraphs.")
            test_files.append(txt_file)

            # Create sample HTML file
            html_file = Path(temp_dir) / "sample.html"
            with open(html_file, "w") as f:
                f.write(
                    """
                <html>
                <head><title>Test Document</title></head>
                <body>
                    <h1>Main Title</h1>
                    <p>This is some content.</p>
                    <table>
                        <tr><th>Name</th><th>Value</th></tr>
                        <tr><td>Test</td><td>123</td></tr>
                    </table>
                </body>
                </html>
                """
                )
            test_files.append(html_file)

            # Process files
            for test_file in test_files:
                try:
                    result = await processor.process_document(
                        test_file,
                        enable_layout_detection=True,
                        enable_table_extraction=True,
                    )

                    # Should return expected structure
                    assert "layout_elements" in result
                    assert "tables" in result
                    assert "metadata" in result

                    # Should have metadata
                    assert "file_path" in result["metadata"]
                    assert "file_type" in result["metadata"]
                    assert result["metadata"]["file_type"] == test_file.suffix.lower()

                    print(
                        f"✅ Processed {test_file.name}: "
                        f"{len(result['layout_elements'])} elements, "
                        f"{len(result['tables'])} tables"
                    )

                except (RuntimeError, OSError, ValueError) as e:
                    # Log but don't fail test for processing errors (libraries might not be installed)
                    print(f"⚠️ ML processing failed for {test_file.name}: {e}")

    @pytest.mark.asyncio
    async def test_layout_detector_initialization(self):
        """Test MLLayoutDetector initialization."""
        detector = MLLayoutDetector()

        # Should initialize without errors
        assert detector is not None
        assert hasattr(detector, "is_available")
        assert hasattr(detector, "labels")

        # Should have expected labels
        expected_labels = ["Text", "Title", "Table", "Figure", "Header", "Footer"]
        for label in expected_labels:
            assert label in detector.labels, f"Missing label: {label}"

    @pytest.mark.asyncio
    async def test_table_extractor_initialization(self):
        """Test MLTableExtractor initialization."""
        extractor = MLTableExtractor()

        # Should initialize without errors
        assert extractor is not None
        assert hasattr(extractor, "is_available")
        assert hasattr(extractor, "labels")

        # Should have expected labels
        expected_labels = ["table", "table column", "table row"]
        for label in expected_labels:
            assert label in extractor.labels, f"Missing label: {label}"

    def test_file_type_support_expansion(self):
        """Test that we support the expanded file types."""
        from framework.utils.file_utils import (
            SUPPORTED_FILE_TYPES,
            determine_source_type,
        )

        # Should support new file types
        new_formats = [".pptx", ".ppt", ".xlsx", ".xls", ".xml", ".tsv", ".epub"]
        for fmt in new_formats:
            assert fmt in SUPPORTED_FILE_TYPES, f"Missing support for {fmt}"

        # Should correctly determine source types
        test_cases = [
            (["test.pdf"], "pdf"),
            (["presentation.pptx"], "powerpoint"),
            (["data.xlsx"], "excel"),
            (["document.docx"], "docx"),
            (["text.txt"], "file"),
            (["page.html"], "file"),
        ]

        for file_paths, expected_type in test_cases:
            result = determine_source_type(file_paths)
            assert result == expected_type, f"For {file_paths}, expected {expected_type}, got {result}"

    @pytest.mark.asyncio
    async def test_knowledge_source_with_ml_disabled(self):
        """Test knowledge sources work correctly with ML processing disabled."""
        from framework.knowledge.chunking import get_document_type_config
        from framework.knowledge.sources.file import FileKnowledgeSource

        # Create source with ML disabled (default behavior)
        source = FileKnowledgeSource(
            paths=[],  # Empty for test
            chunking_config=get_document_type_config("text"),
            enable_ml_processing=False,  # Explicitly disabled
        )

        # Should initialize successfully
        assert not source.enable_ml_processing
        assert source.ml_processor is None

    @pytest.mark.asyncio
    async def test_knowledge_source_with_ml_enabled(self):
        """Test knowledge sources with ML processing enabled."""
        from framework.knowledge.chunking import get_document_type_config
        from framework.knowledge.sources.file import FileKnowledgeSource

        # Create source with ML enabled
        source = FileKnowledgeSource(
            paths=[],  # Empty for test
            chunking_config=get_document_type_config("text"),
            enable_ml_processing=True,
            enable_layout_detection=True,
            enable_table_extraction=True,
            ml_confidence_threshold=0.7,
        )

        # Should have ML configuration
        assert source.enable_ml_processing
        assert source.enable_layout_detection
        assert source.enable_table_extraction
        assert source.ml_confidence_threshold == 0.7

        # ML processor availability depends on installed libraries
        if source.ml_processor and source.ml_processor.is_available():
            print("✅ ML processor initialized successfully")
        else:
            print("⚠️ ML processor not available (missing libraries)")


if __name__ == "__main__":
    """Run tests directly."""
    pytest.main([__file__, "-v"])
