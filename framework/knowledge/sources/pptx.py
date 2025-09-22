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
        chunking_config: ChunkingConfig | None = None,
        # Legacy parameters for backward compatibility
        chunk_size: int = 800,  # Smaller for slide-based content
        chunk_overlap: int = 100,
        enable_llm_enrichment: bool = False,
        extra_metadata: dict | None = None,
        per_file_metadata: dict | None = None,
        # ML processing parameters
        enable_ml_processing: bool = True,  # Default enabled for PowerPoint
        enable_layout_detection: bool = True,
        enable_table_extraction: bool = True,
        ml_confidence_threshold: float = 0.6,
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

        # Initialize ML processor
        self.ml_processor = None
        if self.enable_ml_processing:
            try:
                from ..processors.universal_ml_processor import UniversalMLProcessor

                self.ml_processor = UniversalMLProcessor()
                if self.ml_processor.is_available():
                    logger.info(
                        "✅ ML processing enabled for PowerPointKnowledgeSource"
                    )
                else:
                    logger.warning("⚠️ ML processing requested but not available")
                    self.enable_ml_processing = False
            except ImportError as e:
                logger.warning(f"⚠️ Could not initialize ML processor: {e}")
                self.enable_ml_processing = False

        # Use provided config or create default with legacy parameters
        self.chunking_config = self._configure_chunking(
            chunking_config, chunk_size, chunk_overlap, "docx"  # Similar to docx
        )

        # Create appropriate chunker
        self.chunker = DocumentSplitter.create_chunker(self.chunking_config)

    async def _read_powerpoint(self, file_path: str) -> tuple[str, dict]:
        """
        Reads a PowerPoint file and returns its text content with metadata.

        Uses python-pptx for basic extraction, then ML for enhanced analysis.
        """
        try:
            # Try to use python-pptx for basic extraction
            try:
                from pptx import Presentation

                presentation = Presentation(file_path)

                content_parts = []
                metadata = {"slide_count": len(presentation.slides), "slides": []}

                for slide_idx, slide in enumerate(presentation.slides):
                    slide_content = []
                    slide_metadata = {
                        "slide_number": slide_idx + 1,
                        "layout_name": (
                            slide.slide_layout.name if slide.slide_layout else "Unknown"
                        ),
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
                        slide_text = (
                            f"\n=== SLIDE {slide_idx + 1}: {slide_metadata['layout_name']} ===\n"
                            + "\n".join(slide_content)
                        )
                        content_parts.append(slide_text)
                        metadata["slides"].append(slide_metadata)

                content = "\n\n".join(content_parts)
                logger.debug(
                    f"Extracted content from PowerPoint: {len(content)} chars, {len(presentation.slides)} slides"
                )

                return content, metadata

            except ImportError:
                logger.warning("python-pptx not available, using fallback extraction")
                # Fallback to basic text reading
                with open(file_path, "rb") as f:
                    # Very basic fallback - just return file info
                    return f"PowerPoint file: {os.path.basename(file_path)}", {
                        "slide_count": 0
                    }

        except Exception as e:
            logger.error(f"Error reading PowerPoint file {file_path}: {e}")
            return "", {}

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Load and process PowerPoint files with ML enhancement.
        """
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
                try:
                    base = Path(file_path).name
                    per_file = self.per_file_metadata.get(base, {})
                    if self.extra_metadata:
                        chunking_metadata.update(self.extra_metadata)
                    if per_file:
                        chunking_metadata.update(per_file)
                except Exception:
                    pass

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

                # Split content into enhanced chunks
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
                    f"Successfully processed PowerPoint {file_path} into {len(enhanced_chunks)} chunks using {self.chunking_config.strategy.value} strategy"
                )

            except Exception as e:
                logger.error(f"Error processing PowerPoint file {file_path}: {e}")
                continue
