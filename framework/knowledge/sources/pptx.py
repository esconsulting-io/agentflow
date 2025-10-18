"""
PowerPoint Knowledge Source

Specialized knowledge source for PowerPoint presentations (.pptx, .ppt)
with ML-powered layout detection and table extraction.
"""

import logging
import os
from collections.abc import AsyncGenerator
from pathlib import Path

from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import ChunkingConfig, DocumentSplitter

logger = logging.getLogger(__name__)


class PowerPointKnowledgeSource(BaseKnowledgeSource):
    """
    Knowledge source for PowerPoint files with ML-enhanced processing.

    Extracts content from .pptx and .ppt files including:
    - Slide titles and content
    - Bullet points and text
    - Tables within slides
    - Speaker notes
    - Slide structure and layout
    """

    def __init__(
        self,
        paths: list[str],
        chunking_config: ChunkingConfig,
        enable_llm_enrichment: bool = False,
        enrichment_schema=None,
        kb_metadata: dict | None = None,
    ):
        self.paths = paths
        self.enable_llm_enrichment = enable_llm_enrichment
        self.enrichment_schema = enrichment_schema
        self.kb_metadata = kb_metadata or {}
        self.chunking_config = chunking_config
        self.chunker = DocumentSplitter.create_chunker(chunking_config)

    async def _read_powerpoint(self, file_path: str) -> tuple[str, dict]:
        """
        Reads a PowerPoint file and returns its text content with metadata.

        Requires python-pptx - will fail if not installed.
        """
        from pptx import Presentation

        presentation = Presentation(file_path)

        content_parts = []
        metadata = {"slide_count": len(presentation.slides), "slides": []}

        for slide_idx, slide in enumerate(presentation.slides):
            slide_content = []
            slide_metadata = {
                "slide_number": slide_idx + 1,
                "layout_name": (slide.slide_layout.name if slide.slide_layout else "Unknown"),
            }

            # Extract text from shapes
            for shape in slide.shapes:
                if hasattr(shape, "text") and shape.text.strip():
                    slide_content.append(shape.text.strip())

            # Extract notes if available
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes_text = slide.notes_slide.notes_text_frame.text.strip()
                if notes_text:
                    slide_content.append(f"[Speaker Notes: {notes_text}]")

            if slide_content:
                slide_text = f"\n=== SLIDE {slide_idx + 1}: {slide_metadata['layout_name']} ===\n" + "\n".join(
                    slide_content
                )
                content_parts.append(slide_text)
                metadata["slides"].append(slide_metadata)

        content = "\n\n".join(content_parts)
        logger.debug(
            f"Extracted content from PowerPoint: {len(content)} chars, {len(presentation.slides)} slides"
        )

        return content, metadata

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Load and process PowerPoint files with ML enhancement and batch enrichment.
        """
        # Step 1: Load all files and prepare metadata
        files_to_process = []
        
        for file_path in self.paths:
            try:
                logger.info(f"Processing PowerPoint file: {file_path}")

                # Read PowerPoint content
                content, ppt_metadata = await self._read_powerpoint(file_path)
                if not content.strip():
                    logger.warning(f"No content extracted from {file_path}")
                    continue

                # Prepare metadata for chunking
                file_stat = os.stat(file_path)
                file_size = file_stat.st_size
                file_ext = Path(file_path).suffix.lower()

                chunking_metadata = {
                    "source_file": file_path,
                    "source_type": "powerpoint",
                    "file_name": os.path.basename(file_path),
                    "file_size": file_size,
                    "file_extension": file_ext,
                    **ppt_metadata,  # Include PowerPoint-specific metadata
                }

                # Merge user-supplied metadata
                base = Path(file_path).name
                if self.kb_metadata:
                    chunking_metadata.update(self.kb_metadata)

                # Apply ML processing if enabled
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
                        if ml_results.get("tables") or ml_results.get("layout_elements"):
                            enhanced_content, ml_metadata = await self.ml_processor.enhance_document_content(
                                content, file_path, ml_results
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

                files_to_process.append({
                    "path": file_path,
                    "content": content,
                    "metadata": chunking_metadata,
                    "ml_results": ml_results,  # Store ML results for later reference
                })

            except Exception as e:
                logger.error(f"Error loading PowerPoint file {file_path}: {e}")
                continue

        # Step 2: Batch enrich all files if configured
        if self.enrichment_schema and files_to_process:
            try:
                from framework.knowledge.enrichment import EnrichmentProcessor
                
                processor = EnrichmentProcessor(self.enrichment_schema)
                
                # Prepare batch items: (content, context) tuples
                batch_items = [
                    (
                        file_data["content"],
                        {"filename": file_data["path"], "file_size": file_data["metadata"]["file_size"]}
                    )
                    for file_data in files_to_process
                ]
                
                # Batch enrich in parallel
                enrichment_results = await processor.enrich_batch(batch_items)
                
                # Apply enrichment results to metadata
                for file_data, result in zip(files_to_process, enrichment_results):
                    if result["success"]:
                        file_data["metadata"].update(result["metadata"])
                    else:
                        logger.warning(f"Enrichment failed for {file_data['path']}: {result.get('warnings', [])}")
                        
            except Exception as e:
                logger.warning(f"Batch enrichment failed, skipping: {e}")

        # Step 3: Chunk and yield documents
        for file_data in files_to_process:
            try:
                # Split content into enhanced chunks
                enhanced_chunks = await self.chunker.chunk_text_with_metadata(
                    file_data["content"],
                    file_data["path"],
                    file_data["metadata"],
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
                                    if hasattr(enhanced_doc.quality_metrics, "model_dump")
                                    else enhanced_doc.quality_metrics.dict()
                                )
                                if enhanced_doc.quality_metrics
                                else None
                            ),
                            "chunking_strategy": self.chunking_config.strategy.value,
                            "token_count": (
                                enhanced_doc.quality_metrics.token_count if enhanced_doc.quality_metrics else None
                            ),
                            "character_count": (
                                enhanced_doc.quality_metrics.character_count if enhanced_doc.quality_metrics else None
                            ),
                            # ML processing results
                            "ml_processing_applied": self.enable_ml_processing,
                            "ml_tables_extracted": (len(file_data["ml_results"].get("tables", [])) if file_data["ml_results"] else 0),
                            "ml_elements_extracted": (len(file_data["ml_results"].get("layout_elements", [])) if file_data["ml_results"] else 0),
                        },
                    )

            except Exception as e:
                logger.error(f"Error processing PowerPoint file {file_data['path']}: {e}")
                continue
