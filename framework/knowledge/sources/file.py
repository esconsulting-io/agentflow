import asyncio
import os
import uuid
import logging
from typing import List, AsyncGenerator, Optional
from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import DocumentSplitter, ChunkingConfig, get_document_type_config
from framework.knowledge.utils import get_document_type_from_extension

logger = logging.getLogger(__name__)

class FileKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads and chunks text from local files using enhanced chunking strategies.
    """
    def __init__(
        self,
        paths: List[str],
        chunking_config: Optional[ChunkingConfig] = None,
        # Legacy parameters for backward compatibility
        chunk_size: int = 1000,
        chunk_overlap: int = 200,
    ):
        self.paths = paths
        
        # Use provided config or create default
        if chunking_config:
            self.chunking_config = chunking_config
        else:
            # Create default config with legacy parameters
            self.chunking_config = get_document_type_config('text')
            self.chunking_config.chunk_size = chunk_size
            self.chunking_config.chunk_overlap = chunk_overlap
        
        # Create appropriate chunker
        self.chunker = DocumentSplitter.create_chunker(self.chunking_config)

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Reads files from the specified paths, chunks them using enhanced strategies, and yields Documents.
        """
        for file_path in self.paths:
            if not os.path.isfile(file_path):
                logger.warning(f"Path {file_path} does not exist or is not a file. Skipping.")
                continue

            try:
                # Read file asynchronously
                loop = asyncio.get_running_loop()
                with open(file_path, "r", encoding="utf-8") as f:
                    content = await loop.run_in_executor(None, f.read)

                # Get file metadata
                file_mod_time = os.path.getmtime(file_path)
                file_size = os.path.getsize(file_path)
                file_ext = os.path.splitext(file_path)[1].lower()
                
                # Determine document type based on extension
                doc_type = get_document_type_from_extension(file_ext)

                # Prepare metadata for chunking
                chunking_metadata = {
                    "source_file": file_path,
                    "source_type": doc_type,
                    "last_modified": file_mod_time,
                    "file_size": file_size,
                    "file_extension": file_ext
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
                    
                logger.info(f"Successfully processed {file_path} into {len(enhanced_chunks)} chunks using {self.chunking_config.strategy.value} strategy")
                
            except Exception as e:
                logger.error(f"Error processing file {file_path}: {e}")
                continue

 