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
        enable_llm_enrichment: bool = False,
        extra_metadata: Optional[dict] = None,
        per_file_metadata: Optional[dict] = None,
    ):
        self.paths = paths
        self.enable_llm_enrichment = enable_llm_enrichment
        self.extra_metadata = extra_metadata or {}
        self.per_file_metadata = per_file_metadata or {}
        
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

                # Merge user-supplied metadata (global and per-file)
                try:
                    from pathlib import Path as _Path
                    base = _Path(file_path).name
                    per_file = self.per_file_metadata.get(base, {})
                    if self.extra_metadata:
                        chunking_metadata.update(self.extra_metadata)
                    if per_file:
                        chunking_metadata.update(per_file)
                except Exception:
                    pass

                # Split content into enhanced chunks with rich metadata
                enhanced_chunks = await self.chunker.chunk_text_with_metadata(
                    content,
                    file_path,
                    chunking_metadata,
                    enable_llm_enrichment=self.enable_llm_enrichment
                )

                for enhanced_doc in enhanced_chunks:
                    # Convert to base Document format for compatibility
                    yield Document(
                        id=enhanced_doc.id,
                        content=enhanced_doc.content,
                        metadata={
                            **enhanced_doc.metadata,
                            "chunk_quality": (enhanced_doc.quality_metrics.model_dump() if hasattr(enhanced_doc.quality_metrics, "model_dump") else enhanced_doc.quality_metrics.dict()) if enhanced_doc.quality_metrics else None,
                            "chunking_strategy": self.chunking_config.strategy.value,
                            "token_count": enhanced_doc.quality_metrics.token_count if enhanced_doc.quality_metrics else None,
                            "character_count": enhanced_doc.quality_metrics.character_count if enhanced_doc.quality_metrics else None,
                        }
                    )
                    
                logger.info(f"Successfully processed {file_path} into {len(enhanced_chunks)} chunks using {self.chunking_config.strategy.value} strategy")
                
            except Exception as e:
                logger.error(f"Error processing file {file_path}: {e}")
                continue

 