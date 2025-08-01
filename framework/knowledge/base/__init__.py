"""
Enhanced Knowledge Framework Base Classes

This module provides the foundational interfaces and classes for the advanced
document understanding system, supporting multi-modal content, layout-aware
processing, and composable document processing pipelines.
"""

from .document import (
    Document,
    LayoutElement,
    ContentType,
    DocumentMetadata,
    ProcessingInfo
)
from .processor import (
    BaseDocumentProcessor,
    ProcessingResult,
    ProcessingError,
    ProcessingStage,
    CompositeProcessor
)
from .chunker import (
    BaseChunker,
    ChunkingStrategy,
    ChunkingResult
)
from .extractor import (
    BaseContentExtractor,
    ExtractionResult,
    ContentElement,
    ExtractionQuality
)

__all__ = [
    # Document model
    "Document",
    "LayoutElement", 
    "ContentType",
    "DocumentMetadata",
    "ProcessingInfo",
    # Processor interfaces
    "BaseDocumentProcessor",
    "ProcessingResult",
    "ProcessingError",
    "ProcessingStage",
    "CompositeProcessor",
    # Chunker interfaces
    "BaseChunker",
    "ChunkingStrategy",
    "ChunkingResult",
    # Extractor interfaces
    "BaseContentExtractor",
    "ExtractionResult",
    "ContentElement",
    "ExtractionQuality",
] 