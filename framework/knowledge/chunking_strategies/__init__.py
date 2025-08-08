"""
Chunking module initialization.

This module provides enhanced chunking capabilities with multiple strategies,
quality metrics, and document-type-specific configurations.
"""

# Import from the chunking.py file in the parent directory
from ..chunking import (
    # Core configuration classes
    ChunkingConfig,
    ChunkingStrategy,
    LengthFunction,
    OverlapStrategy,
    
    # Quality and document classes
    ChunkQualityMetrics,
    EnhancedDocument,
    
    # Chunker classes
    BaseChunker,
    RecursiveChunker,
    SemanticChunker,
    TokenAwareChunker,
    DocumentSplitter,
    
    # Utility functions
    get_document_type_config,
)

# Export the classes for external use
__all__ = [
    "ChunkingConfig",
    "ChunkingStrategy", 
    "LengthFunction",
    "OverlapStrategy",
    "ChunkQualityMetrics",
    "EnhancedDocument",
    "BaseChunker",
    "RecursiveChunker",
    "SemanticChunker", 
    "TokenAwareChunker",
    "DocumentSplitter",
    "get_document_type_config",
]
