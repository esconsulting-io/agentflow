"""
PowerPoint Knowledge Source

Specialized knowledge source for PowerPoint presentations (.pptx, .ppt).
"""

from collections.abc import AsyncGenerator
import logging
import os
from pathlib import Path

from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import ChunkingConfig, DocumentSplitter
from framework.utils.timeout_utils import run_with_timeout

logger = logging.getLogger(__name__)


class PowerPointKnowledgeSource(BaseKnowledgeSource):
    """
    Knowledge source for PowerPoint files.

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
        enrichment_schema=None,
        kb_metadata: dict | None = None,
    ):
        self.paths = paths
        self.enrichment_schema = enrichment_schema
        self.kb_metadata = kb_metadata or {}
        self.chunking_config = chunking_config
        self.chunker = DocumentSplitter.create_chunker(chunking_config)

    async def _read_powerpoint(self, file_path: str) -> tuple[str, dict]:
        """
        Reads a PowerPoint file and returns its text content with metadata.

        Requires python-pptx - will fail if not installed.
        """

        def read_sync() -> tuple[str, dict]:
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
            logger.debug(f"Extracted content from PowerPoint: {len(content)} chars, {len(presentation.slides)} slides")

            return content, metadata

        return await run_with_timeout(
            read_sync,
            timeout_type="general",
            wrap_errors=False,
        )

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Load and process PowerPoint files with optional batch enrichment.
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
                if self.kb_metadata:
                    chunking_metadata.update(self.kb_metadata)

                files_to_process.append(
                    {
                        "path": file_path,
                        "content": content,
                        "metadata": chunking_metadata,
                    }
                )

            except Exception as e:  # noqa: BLE001 — per-file isolation; continue to next file
                logger.error(f"Error loading PowerPoint file {file_path}: {e}")
                continue

        # Step 2: Batch enrich all files if configured
        await self._apply_batch_enrichment(files_to_process)

        # Step 3: Chunk and yield documents
        for file_data in files_to_process:
            try:
                # Split content into enhanced chunks
                enhanced_chunks = await self.chunker.chunk_text_with_metadata(
                    file_data["content"],
                    file_data["path"],
                    file_data["metadata"],
                    enable_llm_enrichment=False,
                )

                for enhanced_doc in enhanced_chunks:
                    # Convert to base Document format for compatibility
                    yield Document(
                        id=enhanced_doc.id,
                        content=enhanced_doc.content,
                        metadata={
                            **enhanced_doc.metadata,
                            "chunking_strategy": self.chunking_config.strategy.value,
                            "token_count": enhanced_doc.token_count,
                            "character_count": enhanced_doc.character_count,
                        },
                    )

            except Exception as e:  # noqa: BLE001 — per-file isolation; continue to next file
                logger.error(f"Error processing PowerPoint file {file_data['path']}: {e}")
                continue
