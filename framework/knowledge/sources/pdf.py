import asyncio
import os
import uuid
import logging
from typing import List, AsyncGenerator, Optional
import fitz  # PyMuPDF
from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import DocumentSplitter, ChunkingConfig, get_document_type_config

logger = logging.getLogger(__name__)

class PdfKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads text from PDF files using enhanced chunking strategies.
    """
    def __init__(
        self,
        paths: List[str],
        chunking_config: Optional[ChunkingConfig] = None,
        # Legacy parameters for backward compatibility
        chunk_size: int = 800,
        chunk_overlap: int = 150,
    ):
        self.paths = paths
        
        # Use provided config or create PDF-specific default
        if chunking_config:
            self.chunking_config = chunking_config
        else:
            # Create PDF-specific config with legacy parameters
            self.chunking_config = get_document_type_config('pdf')
            self.chunking_config.chunk_size = chunk_size
            self.chunking_config.chunk_overlap = chunk_overlap
        
        # Create appropriate chunker
        self.chunker = DocumentSplitter.create_chunker(self.chunking_config)

    async def _read_pdf(self, file_path: str) -> tuple[str, dict]:
        """Reads a PDF file and returns its text content with metadata."""
        def read_sync():
            doc = fitz.open(file_path)
            text_parts = []
            metadata = {
                "page_count": len(doc),
                "title": doc.metadata.get("title", ""),
                "author": doc.metadata.get("author", ""),
                "subject": doc.metadata.get("subject", ""),
                "creator": doc.metadata.get("creator", ""),
                "producer": doc.metadata.get("producer", ""),
                "creation_date": doc.metadata.get("creationDate", ""),
                "modification_date": doc.metadata.get("modDate", "")
            }
            
            for page_num in range(len(doc)):
                page = doc.load_page(page_num)
                page_text = page.get_text()
                if page_text.strip():  # Only add non-empty pages
                    # Add page information for better chunking
                    text_parts.append(f"\n\n--- Page {page_num + 1} ---\n\n{page_text}")
            
            doc.close()
            return "\n".join(text_parts), metadata

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, read_sync)

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Reads PDF files from the specified paths, extracts text, chunks using enhanced strategies, and yields Documents.
        """
        for file_path in self.paths:
            if not os.path.isfile(file_path) or not file_path.lower().endswith('.pdf'):
                logger.warning(f"Path {file_path} is not a valid PDF file. Skipping.")
                continue

            try:
                # Read PDF asynchronously
                content, pdf_metadata = await self._read_pdf(file_path)
                
                if not content.strip():
                    logger.warning(f"No text content found in PDF {file_path}. Skipping.")
                    continue

                # Get file metadata
                file_mod_time = os.path.getmtime(file_path)
                file_size = os.path.getsize(file_path)

                # Prepare metadata for chunking
                chunking_metadata = {
                    "source_file": file_path,
                    "source_type": "pdf",
                    "last_modified": file_mod_time,
                    "file_size": file_size,
                    "file_extension": ".pdf",
                    **pdf_metadata  # Include PDF-specific metadata
                }

                # Split content into enhanced chunks with rich metadata
                enhanced_chunks = await self.chunker.chunk_text_with_metadata(content, file_path, chunking_metadata)

                for enhanced_doc in enhanced_chunks:
                    # Convert to base Document format for compatibility
                    yield Document(
                        id=enhanced_doc.id,
                        content=enhanced_doc.content,
                        metadata={
                            **enhanced_doc.metadata,
                            "chunk_quality": enhanced_doc.quality_metrics.dict() if enhanced_doc.quality_metrics else None,
                            "chunking_strategy": self.chunking_config.strategy.value,
                            "token_count": enhanced_doc.quality_metrics.token_count if enhanced_doc.quality_metrics else None,
                            "character_count": enhanced_doc.quality_metrics.character_count if enhanced_doc.quality_metrics else None,
                        }
                    )
                    
                logger.info(f"Successfully processed PDF {file_path} into {len(enhanced_chunks)} chunks using {self.chunking_config.strategy.value} strategy")
                
            except Exception as e:
                logger.error(f"Error processing PDF file {file_path}: {e}")
                continue 