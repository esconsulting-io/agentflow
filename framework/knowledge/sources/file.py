import asyncio
import logging
import os
from collections.abc import AsyncGenerator

from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import (
    ChunkingConfig,
    DocumentSplitter,
)

# Import from utils.py in the knowledge directory (not internals/)
from framework.knowledge.utils import get_document_type_from_extension

logger = logging.getLogger(__name__)


class FileKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads and chunks text from local files using enhanced chunking strategies.
    """

    def __init__(
        self,
        paths: list[str],
        chunking_config: ChunkingConfig | None = None,
        # Legacy parameters for backward compatibility
        chunk_size: int = 1000,
        chunk_overlap: int = 200,
        enable_llm_enrichment: bool = False,
        extra_metadata: dict | None = None,
        per_file_metadata: dict | None = None,
        # NEW: ML processing parameters
        enable_ml_processing: bool = False,
        enable_layout_detection: bool = True,
        enable_table_extraction: bool = True,
        ml_confidence_threshold: float = 0.5,
    ):
        self.paths = paths
        self.enable_llm_enrichment = enable_llm_enrichment
        self.extra_metadata = extra_metadata or {}
        self.per_file_metadata = per_file_metadata or {}

        # ML processing configuration
        self.enable_ml_processing = enable_ml_processing
        self.enable_layout_detection = enable_layout_detection
        self.enable_table_extraction = enable_table_extraction
        self.ml_confidence_threshold = ml_confidence_threshold

        # Initialize ML processor if needed
        self.ml_processor = None
        if self.enable_ml_processing:
            try:
                from ..processors.universal_ml_processor import UniversalMLProcessor

                self.ml_processor = UniversalMLProcessor()
                if self.ml_processor.is_available():
                    logger.info("✅ ML processing enabled for FileKnowledgeSource")
                else:
                    logger.warning("⚠️ ML processing requested but not available")
                    self.enable_ml_processing = False
            except ImportError as e:
                logger.warning(f"⚠️ Could not initialize ML processor: {e}")
                self.enable_ml_processing = False

        # Use provided config or create default with legacy parameters
        self.chunking_config = self._configure_chunking(
            chunking_config, chunk_size, chunk_overlap, "text"
        )

        # Create appropriate chunker
        self.chunker = DocumentSplitter.create_chunker(self.chunking_config)

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Reads files from the specified paths, chunks them using enhanced strategies, and yields Documents.
        """
        for file_path in self.paths:
            if not os.path.isfile(file_path):
                logger.warning(
                    f"Path {file_path} does not exist or is not a file. Skipping."
                )
                continue

            try:
                # Read file asynchronously
                loop = asyncio.get_running_loop()
                with open(file_path, encoding="utf-8") as f:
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
                    "file_extension": file_ext,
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

                # ENHANCED: Apply ML processing if enabled
                ml_results = {}
                if self.enable_ml_processing and self.ml_processor:
                    try:
                        ml_results = await self.ml_processor.process_document(
                            file_path,
                            enable_layout_detection=self.enable_layout_detection,
                            enable_table_extraction=self.enable_table_extraction,
                            confidence_threshold=self.ml_confidence_threshold,
                        )

                        # Enhance content with ML results
                        if ml_results.get("tables") or ml_results.get(
                            "layout_elements"
                        ):
                            enhanced_content, ml_metadata = (
                                await self.ml_processor.enhance_document_content(
                                    content, file_path, ml_results
                                )
                            )
                            content = enhanced_content
                            chunking_metadata.update(ml_metadata)
                            logger.debug(
                                f"ML processing enhanced {file_path}: "
                                f"{len(ml_results.get('tables', []))} tables, "
                                f"{len(ml_results.get('layout_elements', []))} elements"
                            )
                    except Exception as e:
                        logger.warning(f"ML processing failed for {file_path}: {e}")

                # Split content into enhanced chunks with rich metadata
                try:
                    # Strip common boilerplate headers to avoid polluting embeddings
                    lines = content.split("\n")
                    if (
                        len(lines) >= 3
                        and lines[0].startswith("Title:")
                        and lines[1].startswith("URL:")
                        and lines[2].startswith("Word Count:")
                    ):
                        content = "\n".join(lines[3:])
                except Exception:
                    pass

                enhanced_chunks = await self.chunker.chunk_text_with_metadata(
                    content,
                    file_path,
                    chunking_metadata,
                    enable_llm_enrichment=self.enable_llm_enrichment,
                )

                for enhanced_doc in enhanced_chunks:
                    # Convert to base Document format for compatibility
                    yield Document(
                        id=enhanced_doc.id,
                        content=enhanced_doc.content,
                        metadata={
                            **enhanced_doc.metadata,
                            "chunk_quality": (
                                (
                                    enhanced_doc.quality_metrics.model_dump()
                                    if hasattr(
                                        enhanced_doc.quality_metrics, "model_dump"
                                    )
                                    else enhanced_doc.quality_metrics.dict()
                                )
                                if enhanced_doc.quality_metrics
                                else None
                            ),
                            "chunking_strategy": self.chunking_config.strategy.value,
                            "token_count": (
                                enhanced_doc.quality_metrics.token_count
                                if enhanced_doc.quality_metrics
                                else None
                            ),
                            "character_count": (
                                enhanced_doc.quality_metrics.character_count
                                if enhanced_doc.quality_metrics
                                else None
                            ),
                            # ML processing results
                            "ml_processing_applied": self.enable_ml_processing,
                            "ml_tables_extracted": (
                                len(ml_results.get("tables", [])) if ml_results else 0
                            ),
                            "ml_elements_extracted": (
                                len(ml_results.get("layout_elements", []))
                                if ml_results
                                else 0
                            ),
                        },
                    )

                logger.info(
                    f"Successfully processed {file_path} into {len(enhanced_chunks)} chunks using {self.chunking_config.strategy.value} strategy"
                )

            except Exception as e:
                logger.error(f"Error processing file {file_path}: {e}")
                continue
