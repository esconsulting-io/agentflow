"""
Tests for Enhanced Document Model and Base Classes

These tests verify the functionality of our enhanced document understanding
base classes including Document, BaseDocumentProcessor, BaseChunker, and
BaseContentExtractor.
"""

import pytest
import asyncio
from typing import List, Dict, Any, Optional
from datetime import datetime

from framework.knowledge.base import (
    Document, LayoutElement, ContentType, DocumentMetadata, ProcessingInfo,
    BaseDocumentProcessor, ProcessingResult, ProcessingError, ProcessingStage,
    BaseChunker, ChunkingStrategy, ChunkingResult,
    BaseContentExtractor, ContentElement, ExtractionResult, ExtractionQuality
)


class TestDocumentModel:
    """Test the enhanced Document model."""
    
    def test_basic_document_creation(self):
        """Test creating a basic document."""
        doc = Document(content="Test content")
        
        assert doc.content == "Test content"
        assert len(doc.id) > 0
        assert isinstance(doc.metadata, DocumentMetadata)
        assert isinstance(doc.processing_info, ProcessingInfo)
        assert doc.layout_elements == []
    
    def test_document_with_layout_elements(self):
        """Test document with layout elements."""
        layout_element = LayoutElement(
            element_type=ContentType.TEXT,
            bbox=[0.0, 0.0, 100.0, 50.0],
            confidence=0.95,
            text="Sample text",
            page_number=1
        )
        
        doc = Document(
            content="Sample text",
            layout_elements=[layout_element]
        )
        
        assert len(doc.layout_elements) == 1
        assert doc.layout_elements[0].element_type == ContentType.TEXT
        assert doc.layout_elements[0].confidence == 0.95
        
        # Test helper methods
        text_elements = doc.get_text_elements()
        assert len(text_elements) == 1
        assert text_elements[0] == layout_element
        
        table_elements = doc.get_table_elements()
        assert len(table_elements) == 0
    
    def test_document_metadata(self):
        """Test rich document metadata."""
        metadata = DocumentMetadata(
            source_file="test.pdf",
            title="Test Document",
            author="Test Author",
            page_count=5,
            document_type="academic_paper"
        )
        
        doc = Document(
            content="Test content",
            metadata=metadata
        )
        
        assert doc.metadata.source_file == "test.pdf"
        assert doc.metadata.title == "Test Document"
        assert doc.metadata.page_count == 5
        assert doc.metadata.document_type == "academic_paper"
    
    def test_legacy_document_conversion(self):
        """Test conversion from legacy document format."""
        # Mock legacy document
        class LegacyDoc:
            def __init__(self):
                self.id = "legacy-123"
                self.content = "Legacy content"
                self.metadata = {
                    "source_file": "legacy.pdf",
                    "page_number": 1,
                    "chunk_number": 2
                }
        
        legacy_doc = LegacyDoc()
        enhanced_doc = Document.from_legacy_document(legacy_doc)
        
        assert enhanced_doc.id == "legacy-123"
        assert enhanced_doc.content == "Legacy content"
        assert enhanced_doc.metadata.source_file == "legacy.pdf"
        assert enhanced_doc.metadata.custom["chunk_number"] == 2
    
    def test_bbox_validation(self):
        """Test bounding box validation."""
        # Valid bbox
        element = LayoutElement(
            element_type=ContentType.TEXT,
            bbox=[0.0, 0.0, 100.0, 50.0],
            confidence=0.95
        )
        assert element.bbox == [0.0, 0.0, 100.0, 50.0]
        
        # Invalid bbox (wrong number of coordinates)
        with pytest.raises(ValueError, match="exactly 4 coordinates"):
            LayoutElement(
                element_type=ContentType.TEXT,
                bbox=[0.0, 0.0, 100.0],  # Missing y2
                confidence=0.95
            )
        
        # Invalid bbox (x1 <= x0)
        with pytest.raises(ValueError, match="Invalid bounding box"):
            LayoutElement(
                element_type=ContentType.TEXT,
                bbox=[100.0, 0.0, 50.0, 50.0],  # x1 < x0
                confidence=0.95
            )


class MockDocumentProcessor(BaseDocumentProcessor):
    """Mock processor for testing."""
    
    def __init__(self, should_fail: bool = False):
        super().__init__(name="mock_processor", version="1.0")
        self.should_fail = should_fail
    
    async def process(self, source, **kwargs) -> ProcessingResult:
        if self.should_fail:
            raise ProcessingError(
                message="Mock processing error",
                stage=ProcessingStage.TEXT_EXTRACTION
            )
        
        # Create a simple processed document
        if isinstance(source, str):
            content = f"Processed: {source}"
        elif isinstance(source, bytes):
            content = f"Processed bytes: {len(source)} bytes"
        elif isinstance(source, Document):
            content = f"Processed: {source.content}"
        else:
            content = "Processed unknown source"
        
        doc = Document(content=content)
        
        return ProcessingResult(
            success=True,
            documents=[doc],
            processing_time_ms=100.0,
            stage_timings={"text_extraction": 100.0}
        )
    
    async def process_batch(self, sources, **kwargs) -> List[ProcessingResult]:
        results = []
        for source in sources:
            result = await self.process(source, **kwargs)
            results.append(result)
        return results
    
    def get_supported_formats(self) -> List[str]:
        return ["text/plain", "application/pdf"]
    
    def get_processing_stages(self) -> List[ProcessingStage]:
        return [ProcessingStage.TEXT_EXTRACTION]


class TestDocumentProcessor:
    """Test the BaseDocumentProcessor interface."""
    
    @pytest.mark.asyncio
    async def test_successful_processing(self):
        """Test successful document processing."""
        processor = MockDocumentProcessor()
        result = await processor.process("test content")
        
        assert result.success is True
        assert len(result.documents) == 1
        assert result.documents[0].content == "Processed: test content"
        assert result.processing_time_ms == 100.0
        assert "text_extraction" in result.stage_timings
    
    @pytest.mark.asyncio
    async def test_processing_error(self):
        """Test processing error handling."""
        processor = MockDocumentProcessor(should_fail=True)
        
        with pytest.raises(ProcessingError) as exc_info:
            await processor.process("test content")
        
        assert exc_info.value.stage == ProcessingStage.TEXT_EXTRACTION
        assert "Mock processing error" in str(exc_info.value)
    
    @pytest.mark.asyncio
    async def test_batch_processing(self):
        """Test batch processing."""
        processor = MockDocumentProcessor()
        sources = ["content1", "content2", "content3"]
        
        results = await processor.process_batch(sources)
        
        assert len(results) == 3
        for i, result in enumerate(results):
            assert result.success is True
            assert result.documents[0].content == f"Processed: content{i+1}"
    
    def test_processor_capabilities(self):
        """Test processor capability reporting."""
        processor = MockDocumentProcessor()
        capabilities = processor.get_capabilities()
        
        assert capabilities["name"] == "mock_processor"
        assert capabilities["version"] == "1.0"
        assert "text/plain" in capabilities["supported_formats"]
        assert "text_extraction" in capabilities["stages"]


class MockChunker(BaseChunker):
    """Mock chunker for testing."""
    
    def __init__(self):
        super().__init__(
            strategy=ChunkingStrategy.SEMANTIC,
            chunk_size=100,
            chunk_overlap=20
        )
    
    async def chunk_document(self, document: Document, **kwargs) -> ChunkingResult:
        # Simple chunking by splitting on sentences
        import time
        start_time = time.perf_counter()
        
        sentences = document.content.split('.')
        chunks = []
        
        for i, sentence in enumerate(sentences):
            if sentence.strip():
                chunk_doc = self._create_chunk_document(
                    parent_doc=document,
                    content=sentence.strip() + '.',
                    chunk_index=i
                )
                chunks.append(chunk_doc)
        
        end_time = time.perf_counter()
        processing_time = (end_time - start_time) * 1000
        
        coherence_score = self.calculate_semantic_coherence(chunks)
        
        return ChunkingResult(
            chunks=chunks,
            original_length=len(document.content),
            total_chunks=len(chunks),
            avg_chunk_size=sum(len(c.content) for c in chunks) / max(len(chunks), 1),
            semantic_coherence_score=coherence_score,
            strategy_used=self.strategy,
            processing_time_ms=processing_time
        )


class TestChunker:
    """Test the BaseChunker interface."""
    
    @pytest.mark.asyncio
    async def test_basic_chunking(self):
        """Test basic document chunking."""
        chunker = MockChunker()
        doc = Document(content="First sentence. Second sentence. Third sentence.")
        
        result = await chunker.chunk_document(doc)
        
        assert len(result.chunks) == 3
        assert result.strategy_used == ChunkingStrategy.SEMANTIC
        assert result.total_chunks == 3
        assert result.original_length == len(doc.content)
        
        # Check chunk content
        assert "First sentence." in result.chunks[0].content
        assert "Second sentence." in result.chunks[1].content
        assert "Third sentence." in result.chunks[2].content
        
        # Check chunk metadata
        for i, chunk in enumerate(result.chunks):
            assert chunk.chunk_index == i
            assert chunk.parent_doc_id == doc.id
            assert chunk.chunk_type == ChunkingStrategy.SEMANTIC.value
    
    def test_chunk_validation(self):
        """Test chunk validation."""
        chunker = MockChunker()
        
        # Create test chunks
        good_chunk = Document(content="This is a good chunk with adequate length.")
        empty_chunk = Document(content="")
        small_chunk = Document(content="Hi.")
        large_chunk = Document(content="x" * 1000)  # Way over chunk_size of 100
        
        chunks = [good_chunk, empty_chunk, small_chunk, large_chunk]
        warnings = chunker.validate_chunks(chunks)
        
        assert len(warnings) > 0
        assert any("Empty chunks" in w for w in warnings)
        assert any("Oversized chunks" in w for w in warnings)


class MockContentExtractor(BaseContentExtractor):
    """Mock content extractor for testing."""
    
    def __init__(self):
        super().__init__(
            extractor_name="mock_extractor",
            supported_types=[ContentType.TEXT, ContentType.TABLE],
            min_confidence_threshold=0.7
        )
    
    async def extract(self, document: Document, target_types=None, **kwargs) -> ExtractionResult:
        import time
        start_time = time.perf_counter()
        
        elements = []
        
        # Mock text extraction
        if not target_types or ContentType.TEXT in target_types:
            text_element = self._create_content_element(
                element_type=ContentType.TEXT,
                confidence=0.9,
                text_content=document.content,
                processing_notes=["Extracted from mock document"]
            )
            elements.append(text_element)
        
        # Mock table extraction (if document contains "table")
        if (not target_types or ContentType.TABLE in target_types) and "table" in document.content.lower():
            table_element = self._create_content_element(
                element_type=ContentType.TABLE,
                confidence=0.8,
                structured_data={"rows": 2, "cols": 3, "data": [["A", "B", "C"], ["1", "2", "3"]]},
                processing_notes=["Mock table extraction"]
            )
            elements.append(table_element)
        
        end_time = time.perf_counter()
        processing_time = (end_time - start_time) * 1000
        
        quality_metrics = self.calculate_quality_metrics(elements)
        
        return ExtractionResult(
            elements=elements,
            total_elements_found=len(elements),
            successful_extractions=len([e for e in elements if e.quality != ExtractionQuality.FAILED]),
            failed_extractions=len([e for e in elements if e.quality == ExtractionQuality.FAILED]),
            avg_confidence=quality_metrics["avg_confidence"],
            quality_distribution=quality_metrics["quality_distribution"],
            processing_time_ms=processing_time,
            models_used=["mock_model_v1"]
        )


class TestContentExtractor:
    """Test the BaseContentExtractor interface."""
    
    @pytest.mark.asyncio
    async def test_basic_extraction(self):
        """Test basic content extraction."""
        extractor = MockContentExtractor()
        doc = Document(content="This is a test document.")
        
        result = await extractor.extract(doc)
        
        assert len(result.elements) == 1
        assert result.elements[0].element_type == ContentType.TEXT
        assert result.elements[0].text_content == doc.content
        assert result.successful_extractions == 1
        assert result.failed_extractions == 0
    
    @pytest.mark.asyncio
    async def test_table_extraction(self):
        """Test table extraction."""
        extractor = MockContentExtractor()
        doc = Document(content="This document contains a table with data.")
        
        result = await extractor.extract(doc)
        
        # Should extract both text and table
        assert len(result.elements) == 2
        
        text_elements = [e for e in result.elements if e.element_type == ContentType.TEXT]
        table_elements = [e for e in result.elements if e.element_type == ContentType.TABLE]
        
        assert len(text_elements) == 1
        assert len(table_elements) == 1
        
        table = table_elements[0]
        assert table.structured_data is not None
        assert "rows" in table.structured_data
        assert "data" in table.structured_data
    
    @pytest.mark.asyncio
    async def test_targeted_extraction(self):
        """Test extraction with specific target types."""
        extractor = MockContentExtractor()
        doc = Document(content="This document contains a table with data.")
        
        # Extract only tables
        result = await extractor.extract(doc, target_types=[ContentType.TABLE])
        
        assert len(result.elements) == 1
        assert result.elements[0].element_type == ContentType.TABLE
    
    def test_quality_filtering(self):
        """Test quality filtering functionality."""
        extractor = MockContentExtractor()
        
        # Create elements with different quality levels
        high_quality = ContentElement(
            element_id="high",
            element_type=ContentType.TEXT,
            confidence_score=0.95,
            quality=ExtractionQuality.HIGH
        )
        
        medium_quality = ContentElement(
            element_id="medium",
            element_type=ContentType.TEXT,
            confidence_score=0.75,
            quality=ExtractionQuality.MEDIUM
        )
        
        low_quality = ContentElement(
            element_id="low",
            element_type=ContentType.TEXT,
            confidence_score=0.55,
            quality=ExtractionQuality.LOW
        )
        
        elements = [high_quality, medium_quality, low_quality]
        
        # Test confidence filtering
        high_conf = extractor.filter_by_confidence(elements, min_confidence=0.8)
        assert len(high_conf) == 1
        assert high_conf[0].element_id == "high"
        
        # Test quality filtering
        medium_plus = extractor.filter_by_quality(elements, min_quality=ExtractionQuality.MEDIUM)
        assert len(medium_plus) == 2
        assert all(e.element_id in ["high", "medium"] for e in medium_plus)


if __name__ == "__main__":
    # Run tests manually for development
    pytest.main([__file__, "-v"]) 