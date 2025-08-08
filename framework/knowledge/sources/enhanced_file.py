"""
Enhanced File Knowledge Source

This source uses the EnhancedSemanticChunker for superior chunking compared
to the basic RecursiveCharacterTextSplitter approach.
"""

import asyncio
import os
import uuid
import logging
from typing import List, AsyncGenerator

from ..base import BaseKnowledgeSource
from ..base.document import Document as LegacyDocument, DocumentMetadata, ProcessingInfo, Document as EnhancedDocument
from ..chunking_strategies.strategies.enhanced_semantic_chunker import EnhancedSemanticChunker

logger = logging.getLogger(__name__)


class EnhancedFileKnowledgeSource(BaseKnowledgeSource):
    """Enhanced file knowledge source with semantic chunking."""
    
    def __init__(
        self,
        paths: List[str],
        chunk_token_num: int = 512,
        chunk_overlap_percent: int = 20,
        min_chunk_tokens: int = 50,
        language: str = "english"
    ):
        self.paths = paths
        self.chunk_token_num = chunk_token_num
        self.chunk_overlap_percent = chunk_overlap_percent
        self.min_chunk_tokens = min_chunk_tokens
        self.language = language
        
        # Initialize the enhanced chunker
        self.chunker = EnhancedSemanticChunker(
            chunk_token_num=chunk_token_num,
            chunk_overlap_percent=chunk_overlap_percent,
            min_chunk_tokens=min_chunk_tokens,
            language=language
        )
        
        logger.info(f"Enhanced file source initialized with {len(paths)} paths, {self.chunker}")

    async def load(self) -> AsyncGenerator[LegacyDocument, None]:
        """Load and chunk files using enhanced semantic chunking."""
        for file_path in self.paths:
            if not os.path.exists(file_path):
                logger.warning(f"File does not exist: {file_path}")
                continue
            
            try:
                # Read file content
                with open(file_path, 'r', encoding='utf-8') as file:
                    content = file.read()
                
                if not content.strip():
                    logger.warning(f"Empty file: {file_path}")
                    continue
                
                logger.info(f"Processing file: {file_path} ({len(content)} chars)")
                
                # Create enhanced document for chunking
                enhanced_doc = EnhancedDocument(
                    content=content,
                    metadata=DocumentMetadata(
                        title=os.path.basename(file_path),
                        source=file_path,
                        document_type="text_file",
                        file_path=file_path,
                        file_size=len(content)
                    ),
                    processing_info=ProcessingInfo(
                        processor_name="EnhancedFileKnowledgeSource",
                        processing_version="2.0"
                    )
                )
                
                # Use enhanced semantic chunking
                chunking_result = await self.chunker.chunk_document(enhanced_doc)
                
                logger.info(f"Enhanced chunking complete: {chunking_result.total_chunks} chunks, "
                           f"coherence: {chunking_result.semantic_coherence_score:.3f}")
                
                # Convert enhanced chunks to legacy documents for compatibility
                for chunk_doc in chunking_result.chunks:
                    legacy_doc = LegacyDocument(
                        id=str(uuid.uuid4()),
                        content=chunk_doc.content,
                        metadata={
                            "source": file_path,
                            "title": os.path.basename(file_path),
                            "chunk_index": chunk_doc.chunk_index,
                            "chunk_type": chunk_doc.chunk_type,
                            "total_chunks": chunking_result.total_chunks,
                            "coherence_score": chunking_result.semantic_coherence_score,
                            "processing_time_ms": chunking_result.processing_time_ms,
                            "chunking_strategy": "enhanced_semantic",
                            "token_count": self.chunker._count_tokens(chunk_doc.content),
                            "language": self.language
                        }
                    )
                    
                    yield legacy_doc
                    
            except Exception as e:
                logger.error(f"Error processing file {file_path}: {e}")
                continue

    def get_chunking_stats(self) -> dict:
        """Get statistics about the chunking configuration."""
        return {
            "chunker_type": "EnhancedSemanticChunker",
            "chunk_token_num": self.chunk_token_num,
            "chunk_overlap_percent": self.chunk_overlap_percent,
            "min_chunk_tokens": self.min_chunk_tokens,
            "language": self.language,
            "expected_improvement": "Token-based chunking with semantic boundaries"
        }

    def __str__(self) -> str:
        return f"EnhancedFileKnowledgeSource(paths={len(self.paths)}, chunker={self.chunker})"
