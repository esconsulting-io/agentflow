import asyncio
import logging
import os
from collections.abc import AsyncGenerator

import docx

from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import (
    ChunkingConfig,
    DocumentSplitter,
)

logger = logging.getLogger(__name__)


class DocxKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads text from DOCX files using enhanced chunking strategies.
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
        ml_confidence_threshold: float = 0.6,
    ):
        self.paths = paths
        self.enable_llm_enrichment = enable_llm_enrichment
        self.extra_metadata = extra_metadata or {}
        self.per_file_metadata = per_file_metadata or {}

        # Use provided config or create default with legacy parameters
        self.chunking_config = self._configure_chunking(
            chunking_config, chunk_size, chunk_overlap, "docx"
        )

        # Create appropriate chunker
        self.chunker = DocumentSplitter.create_chunker(self.chunking_config)

    async def _read_docx(self, file_path: str) -> tuple[str, dict]:
        """Reads a DOCX file and returns its text content with metadata."""

        def read_sync():
            doc = docx.Document(file_path)
            text_parts = []
            metadata = {
                "paragraph_count": len(doc.paragraphs),
                "has_tables": len(doc.tables) > 0,
                "table_count": len(doc.tables),
                "has_headers": False,
                "has_footers": False,
            }

            # Check for headers and footers
            if doc.sections:
                section = doc.sections[0]
                if section.header.paragraphs:
                    metadata["has_headers"] = any(
                        p.text.strip() for p in section.header.paragraphs
                    )
                if section.footer.paragraphs:
                    metadata["has_footers"] = any(
                        p.text.strip() for p in section.footer.paragraphs
                    )

            # Extract text from paragraphs with structure preservation
            current_section = None
            for para in doc.paragraphs:
                text = para.text.strip()
                if not text:
                    continue

                # Detect potential headers based on style or formatting
                if para.style.name.startswith("Heading") or len(text) < 100:
                    if current_section != text:
                        current_section = text
                        text_parts.append(f"\n\n## {text}\n\n")
                    continue
                else:
                    text_parts.append(text)

            # Extract table content
            for table_idx, table in enumerate(doc.tables):
                text_parts.append(f"\n\n--- Table {table_idx + 1} ---\n")
                for row in table.rows:
                    row_cells = [cell.text.strip() for cell in row.cells]
                    if any(row_cells):  # Only add non-empty rows
                        text_parts.append(" | ".join(row_cells))
                text_parts.append("\n")

            return "\n".join(text_parts), metadata

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, read_sync)

    async def load(self) -> AsyncGenerator[Document, None]:
        """
        Reads DOCX files from the specified paths, extracts text, chunks using enhanced strategies, and yields Documents.
        """
        for file_path in self.paths:
            if not os.path.isfile(file_path) or not file_path.lower().endswith(".docx"):
                logger.warning(f"Path {file_path} is not a valid DOCX file. Skipping.")
                continue

            try:
                # Read DOCX asynchronously
                content, docx_metadata = await self._read_docx(file_path)

                if not content.strip():
                    logger.warning(
                        f"No text content found in DOCX {file_path}. Skipping."
                    )
                    continue

                # Get file metadata
                file_mod_time = os.path.getmtime(file_path)
                file_size = os.path.getsize(file_path)

                # Prepare metadata for chunking
                chunking_metadata = {
                    "source_file": file_path,
                    "source_type": "docx",
                    "last_modified": file_mod_time,
                    "file_size": file_size,
                    "file_extension": ".docx",
                    **docx_metadata,  # Include DOCX-specific metadata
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
                                enhanced_doc.quality_metrics.dict()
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
                        },
                    )

                logger.info(
                    f"Successfully processed DOCX {file_path} into {len(enhanced_chunks)} chunks using {self.chunking_config.strategy.value} strategy"
                )

            except Exception as e:
                logger.error(f"Error processing DOCX file {file_path}: {e}")
                continue
