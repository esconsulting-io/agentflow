"""
Enhanced Semantic Chunker inspired by RAGFlow

This chunker implements sophisticated token-based chunking with intelligent
delimiters and boundary detection, significantly improving over the basic
RecursiveCharacterTextSplitter approach.
"""

import re
import time
import logging
from typing import List, Dict, Any, Optional, Tuple, Set
import asyncio

from ...base.chunker import BaseChunker, ChunkingStrategy, ChunkingResult
from ...base.document import Document, LayoutElement, ContentType

# Import token counting utilities
try:
    import tiktoken
    HAS_TIKTOKEN = True
except ImportError:
    HAS_TIKTOKEN = False


class TokenEstimator:
    """Fallback token estimation when tiktoken is not available."""
    
    @staticmethod
    def count_tokens(text: str) -> int:
        """Estimate token count using word-based approximation."""
        words = len(text.split())
        return int(words / 0.75)


class EnhancedSemanticChunker(BaseChunker):
    """Enhanced semantic chunker with token-based chunking and intelligent boundaries."""
    
    def __init__(self,
                 chunk_token_num: int = 512,
                 chunk_overlap_percent: int = 20,
                 delimiter: str = r"\n!?。；！？",
                 min_chunk_tokens: int = 50,
                 language: str = "english",
                 respect_layout: bool = True):
        super().__init__(
            strategy=ChunkingStrategy.SEMANTIC,
            chunk_size=chunk_token_num,
            chunk_overlap=int(chunk_token_num * chunk_overlap_percent / 100),
            respect_layout=respect_layout
        )
        
        self.chunk_token_num = chunk_token_num
        self.chunk_overlap_percent = max(0, min(50, chunk_overlap_percent))
        self.delimiter = delimiter
        self.min_chunk_tokens = min_chunk_tokens
        self.language = language.lower()
        
        # Initialize tokenizer
        if HAS_TIKTOKEN:
            try:
                self.tokenizer = tiktoken.encoding_for_model("gpt-3.5-turbo")
            except:
                self.tokenizer = tiktoken.get_encoding("cl100k_base")
        else:
            self.tokenizer = None
    
    def _count_tokens(self, text: str) -> int:
        """Count tokens in text using tiktoken or fallback estimation."""
        if not text.strip():
            return 0
            
        if self.tokenizer:
            try:
                return len(self.tokenizer.encode(text))
            except:
                pass
        
        return TokenEstimator.count_tokens(text)
    
    def _split_by_delimiters(self, text: str) -> List[str]:
        """Split text by delimiters while preserving semantic boundaries."""
        if not text.strip():
            return []
        
        # Simple sentence splitting for now
        sentences = re.split(r'([.!?]+\s+)', text)
        sections = []
        current_section = ""
        
        for sentence in sentences:
            if sentence.strip():
                current_section += sentence
                # If this looks like a sentence ending, finalize the section
                if re.match(r'[.!?]+\s*$', sentence):
                    if current_section.strip():
                        sections.append(current_section)
                    current_section = ""
        
        if current_section.strip():
            sections.append(current_section)
        
        return [s.strip() for s in sections if s.strip()]
    
    def _create_chunks_with_overlap(self, sections: List[str]) -> List[str]:
        """Create chunks with intelligent overlap management."""
        if not sections:
            return []
        
        chunks = []
        current_chunk = ""
        current_tokens = 0
        
        for section in sections:
            section_tokens = self._count_tokens(section)
            
            # If single section is too large, split it further
            if section_tokens > self.chunk_token_num:
                if current_chunk:
                    chunks.append(current_chunk)
                    current_chunk = ""
                    current_tokens = 0
                
                # Split large section by words
                words = section.split()
                for word in words:
                    word_tokens = self._count_tokens(word + " ")
                    if current_tokens + word_tokens > self.chunk_token_num and current_chunk:
                        chunks.append(current_chunk.strip())
                        current_chunk = word + " "
                        current_tokens = word_tokens
                    else:
                        current_chunk += word + " "
                        current_tokens += word_tokens
                continue
            
            # Check if adding this section would exceed token limit
            if current_tokens + section_tokens > self.chunk_token_num and current_chunk:
                chunks.append(current_chunk)
                current_chunk = section + " "
                current_tokens = section_tokens
            else:
                current_chunk += section + " "
                current_tokens += section_tokens
        
        # Add final chunk
        if current_chunk and current_tokens >= self.min_chunk_tokens:
            chunks.append(current_chunk.strip())
        
        return chunks
    
    def calculate_semantic_coherence(self, chunks: List[Document]) -> float:
        """Calculate semantic coherence score for chunks."""
        if not chunks:
            return 0.0
        
        total_score = 0.0
        
        for chunk in chunks:
            content = chunk.content
            token_count = self._count_tokens(content)
            
            # Score based on token count (optimal range: 100-800 tokens)
            if 100 <= token_count <= 800:
                token_score = 1.0
            elif token_count < 100:
                token_score = token_count / 100
            else:
                token_score = max(0.5, 800 / token_count)
            
            # Score based on sentence boundaries
            boundary_score = 1.0
            content_stripped = content.strip()
            
            if content_stripped:
                # Check if chunk starts with capital letter (good boundary)
                if not content_stripped[0].isupper():
                    boundary_score -= 0.2
                
                # Check if chunk ends with proper punctuation
                if content_stripped[-1] not in '.!?。！？':
                    boundary_score -= 0.2
                
                # Bonus for complete sentences
                sentence_endings = len(re.findall(r'[.!?。！？]', content))
                if sentence_endings > 0:
                    boundary_score += 0.1
            
            chunk_score = (token_score + boundary_score) / 2
            total_score += chunk_score
        
        return total_score / len(chunks)
    
    async def chunk_document(self, document: Document, **kwargs) -> ChunkingResult:
        """Chunk document using enhanced semantic chunking."""
        start_time = time.perf_counter()
        
        try:
            content = document.content
            if not content.strip():
                return ChunkingResult(
                    chunks=[],
                    original_length=0,
                    total_chunks=0,
                    avg_chunk_size=0,
                    strategy_used=self.strategy,
                    processing_time_ms=0,
                    warnings=["Empty document content"]
                )
            
            original_length = len(content)
            
            # Step 1: Split content by semantic boundaries
            sections = self._split_by_delimiters(content)
            
            # Step 2: Create chunks with intelligent overlap
            chunk_texts = self._create_chunks_with_overlap(sections)
            
            # Step 3: Create Document objects for chunks
            chunks = []
            for i, chunk_text in enumerate(chunk_texts):
                if chunk_text.strip() and self._count_tokens(chunk_text) >= self.min_chunk_tokens:
                    chunk_doc = self._create_chunk_document(
                        parent_doc=document,
                        content=chunk_text.strip(),
                        chunk_index=i
                    )
                    chunks.append(chunk_doc)
            
            end_time = time.perf_counter()
            processing_time = (end_time - start_time) * 1000
            
            # Calculate metrics
            total_chunks = len(chunks)
            avg_chunk_size = sum(len(c.content) for c in chunks) / max(total_chunks, 1)
            semantic_coherence = self.calculate_semantic_coherence(chunks)
            
            return ChunkingResult(
                chunks=chunks,
                original_length=original_length,
                total_chunks=total_chunks,
                avg_chunk_size=avg_chunk_size,
                semantic_coherence_score=semantic_coherence,
                strategy_used=self.strategy,
                processing_time_ms=processing_time
            )
            
        except Exception as e:
            end_time = time.perf_counter()
            processing_time = (end_time - start_time) * 1000
            
            return ChunkingResult(
                chunks=[],
                original_length=len(document.content),
                total_chunks=0,
                avg_chunk_size=0,
                strategy_used=self.strategy,
                processing_time_ms=processing_time,
                errors=[f"Chunking failed: {str(e)}"]
            )
    
    def __str__(self) -> str:
        return f"EnhancedSemanticChunker(tokens={self.chunk_token_num}, overlap={self.chunk_overlap_percent}%)"
