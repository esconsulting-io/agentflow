"""
Base Chunker Interface for Template-Based Chunking

This module provides the foundational interfaces for document chunking,
supporting template-based chunking strategies that are aware of document
structure and layout.
"""

from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional, Union
from pydantic import BaseModel, Field
from enum import Enum
import logging

from .document import Document, LayoutElement, ContentType


class ChunkingStrategy(Enum):
    """Different chunking strategies available."""
    FIXED_SIZE = "fixed_size"           # Traditional fixed-size chunking
    SEMANTIC = "semantic"               # Semantic boundary-aware chunking
    LAYOUT_AWARE = "layout_aware"       # Layout structure-aware chunking
    HIERARCHICAL = "hierarchical"       # Hierarchical document structure
    TEMPLATE_BASED = "template_based"   # Document template-specific chunking
    ADAPTIVE = "adaptive"               # Adaptive chunking based on content


class ChunkingResult(BaseModel):
    """
    Result of document chunking with metrics and quality information.
    """
    chunks: List[Document] = Field(description="Generated document chunks")
    
    # Chunking metrics
    original_length: int = Field(description="Length of original document content")
    total_chunks: int = Field(description="Number of chunks created")
    avg_chunk_size: float = Field(description="Average chunk size in characters")
    
    # Quality metrics
    semantic_coherence_score: Optional[float] = Field(
        None, ge=0.0, le=1.0, 
        description="Score indicating semantic coherence of chunks"
    )
    boundary_quality_score: Optional[float] = Field(
        None, ge=0.0, le=1.0,
        description="Score indicating quality of chunk boundaries"
    )
    
    # Processing information
    strategy_used: ChunkingStrategy = Field(description="Chunking strategy applied")
    processing_time_ms: float = Field(description="Time taken for chunking")
    
    # Warnings and errors
    warnings: List[str] = Field(default_factory=list, description="Chunking warnings")
    errors: List[str] = Field(default_factory=list, description="Chunking errors")


class BaseChunker(ABC):
    """
    Base interface for document chunkers.
    
    This interface defines the contract for all chunking strategies, enabling
    template-based chunking that respects document structure and layout.
    """
    
    def __init__(self, 
                 strategy: ChunkingStrategy,
                 chunk_size: int = 1000,
                 chunk_overlap: int = 200,
                 respect_layout: bool = True):
        self.strategy = strategy
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.respect_layout = respect_layout
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")
    
    @abstractmethod
    async def chunk_document(self, document: Document, **kwargs) -> ChunkingResult:
        """
        Chunk a document according to the chunking strategy.
        
        Args:
            document: Document to chunk
            **kwargs: Additional chunking parameters
            
        Returns:
            ChunkingResult with generated chunks and metrics
        """
        pass
    
    def supports_document_type(self, document_type: str) -> bool:
        """
        Check if this chunker supports the given document type.
        
        Args:
            document_type: Type of document (e.g., 'academic_paper', 'technical_manual')
            
        Returns:
            True if this chunker can handle the document type
        """
        return True  # Base implementation supports all types
    
    def get_optimal_chunk_size(self, document: Document) -> int:
        """
        Calculate optimal chunk size for the given document.
        
        Args:
            document: Document to analyze
            
        Returns:
            Optimal chunk size in characters
        """
        return self.chunk_size
    
    def validate_chunks(self, chunks: List[Document]) -> List[str]:
        """
        Validate the quality of generated chunks.
        
        Args:
            chunks: List of document chunks
            
        Returns:
            List of validation warnings/issues
        """
        warnings = []
        
        # Check for empty chunks
        empty_chunks = [i for i, chunk in enumerate(chunks) if not chunk.content.strip()]
        if empty_chunks:
            warnings.append(f"Empty chunks found at indices: {empty_chunks}")
        
        # Check for very small chunks (might indicate poor chunking)
        min_size = self.chunk_size * 0.1  # 10% of target size
        small_chunks = [i for i, chunk in enumerate(chunks) if len(chunk.content) < min_size]
        if small_chunks and len(small_chunks) > len(chunks) * 0.2:  # More than 20% are small
            warnings.append(f"Many small chunks found: {len(small_chunks)}/{len(chunks)}")
        
        # Check for very large chunks (might indicate chunking failure)
        max_size = self.chunk_size * 2  # 200% of target size
        large_chunks = [i for i, chunk in enumerate(chunks) if len(chunk.content) > max_size]
        if large_chunks:
            warnings.append(f"Oversized chunks found at indices: {large_chunks}")
        
        return warnings
    
    def _create_chunk_document(self, 
                              parent_doc: Document,
                              content: str,
                              chunk_index: int,
                              layout_elements: Optional[List[LayoutElement]] = None) -> Document:
        """
        Create a new Document instance for a chunk.
        
        Args:
            parent_doc: Original document
            content: Chunk content
            chunk_index: Index of this chunk
            layout_elements: Layout elements for this chunk
            
        Returns:
            New Document instance for the chunk
        """
        # Create new metadata based on parent
        chunk_metadata = parent_doc.metadata.copy(deep=True)
        chunk_metadata.custom['chunk_index'] = chunk_index
        chunk_metadata.custom['total_chunks'] = chunk_metadata.custom.get('total_chunks', 1)
        # Preserve chunking strategy for downstream consumers/tests
        chunk_metadata.custom['chunk_strategy'] = self.strategy.value
        chunk_metadata.word_count = len(content.split())
        chunk_metadata.character_count = len(content)
        
        # Create processing info
        processing_info = parent_doc.processing_info.copy(deep=True)
        processing_info.processing_version = "2.0_chunk"
        
        return Document(
            content=content,
            metadata=chunk_metadata,
            processing_info=processing_info,
            layout_elements=layout_elements or [],
            chunk_index=chunk_index,
            parent_doc_id=parent_doc.id,
            chunk_type=self.strategy.value
        )
    
    def _find_semantic_boundaries(self, content: str) -> List[int]:
        """
        Find potential semantic boundaries in text content.
        
        Args:
            content: Text content to analyze
            
        Returns:
            List of character positions that represent semantic boundaries
        """
        boundaries = []
        
        # Paragraph boundaries (double newlines)
        import re
        for match in re.finditer(r'\n\s*\n', content):
            boundaries.append(match.start())
        
        # Sentence boundaries (periods, exclamation marks, question marks)
        for match in re.finditer(r'[.!?]\s+', content):
            boundaries.append(match.end())
        
        # Section headers (lines starting with capital letters after newlines)
        for match in re.finditer(r'\n[A-Z][^\n]*\n', content):
            boundaries.append(match.start())
        
        return sorted(set(boundaries))
    
    def _respect_layout_boundaries(self, 
                                  content: str,
                                  layout_elements: List[LayoutElement],
                                  chunk_boundaries: List[int]) -> List[int]:
        """
        Adjust chunk boundaries to respect layout structure.
        
        Args:
            content: Document content
            layout_elements: Layout elements from the document
            chunk_boundaries: Proposed chunk boundaries
            
        Returns:
            Adjusted chunk boundaries that respect layout
        """
        if not self.respect_layout or not layout_elements:
            return chunk_boundaries
        
        # Find layout element boundaries
        layout_boundaries = set()
        current_pos = 0
        
        for element in sorted(layout_elements, key=lambda x: x.reading_order or 0):
            if element.text:
                # Find where this element's text appears in content
                element_start = content.find(element.text, current_pos)
                if element_start != -1:
                    layout_boundaries.add(element_start)
                    layout_boundaries.add(element_start + len(element.text))
                    current_pos = element_start + len(element.text)
        
        # Adjust chunk boundaries to align with layout boundaries
        adjusted_boundaries = []
        
        for boundary in chunk_boundaries:
            # Find the closest layout boundary
            closest_layout_boundary = min(
                layout_boundaries,
                key=lambda x: abs(x - boundary),
                default=boundary
            )
            
            # Only adjust if the layout boundary is close (within 10% of chunk size)
            if abs(closest_layout_boundary - boundary) < self.chunk_size * 0.1:
                adjusted_boundaries.append(closest_layout_boundary)
            else:
                adjusted_boundaries.append(boundary)
        
        return sorted(set(adjusted_boundaries))
    
    def calculate_semantic_coherence(self, chunks: List[Document]) -> float:
        """
        Calculate semantic coherence score for the chunks.
        
        This is a placeholder implementation. A real implementation would use
        NLP techniques to measure semantic coherence.
        
        Args:
            chunks: List of document chunks
            
        Returns:
            Coherence score between 0.0 and 1.0
        """
        if not chunks:
            return 0.0
        
        # Simple heuristic: longer chunks with fewer very short sentences
        # typically have better coherence
        total_score = 0.0
        
        for chunk in chunks:
            sentences = chunk.content.split('.')
            avg_sentence_length = sum(len(s.strip()) for s in sentences) / max(len(sentences), 1)
            
            # Normalize to 0-1 range (assuming good sentences are 20-100 chars)
            sentence_score = min(1.0, max(0.0, (avg_sentence_length - 20) / 80))
            
            # Bonus for chunks that don't start/end mid-sentence
            boundary_score = 1.0
            if chunk.content.strip() and not chunk.content[0].isupper():
                boundary_score -= 0.2
            if chunk.content.strip() and chunk.content[-1] not in '.!?':
                boundary_score -= 0.2
            
            chunk_score = (sentence_score + boundary_score) / 2
            total_score += chunk_score
        
        return total_score / len(chunks)
    
    def __str__(self) -> str:
        """String representation of the chunker."""
        return f"{self.__class__.__name__}(strategy={self.strategy.value}, size={self.chunk_size})"
    
    def __repr__(self) -> str:
        """Detailed representation for debugging."""
        return (f"{self.__class__.__name__}(strategy={self.strategy.value}, "
                f"chunk_size={self.chunk_size}, overlap={self.chunk_overlap}, "
                f"respect_layout={self.respect_layout})") 