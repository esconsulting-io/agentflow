import asyncio
import logging
import os
from collections.abc import AsyncGenerator

import fitz  # PyMuPDF

from framework.attachments.enhanced_pdf_parser import enhanced_pdf_parser
from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import (
    ChunkingConfig,
    DocumentSplitter,
)

logger = logging.getLogger(__name__)


class PdfKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads text from PDF files using enhanced chunking strategies.
    """

    def __init__(
        self,
        paths: list[str],
        chunking_config: ChunkingConfig | None = None,
        # Legacy parameters for backward compatibility
        chunk_size: int = 800,
        chunk_overlap: int = 150,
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
            chunking_config, chunk_size, chunk_overlap, "pdf"
        )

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
                "modification_date": doc.metadata.get("modDate", ""),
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
            if not os.path.isfile(file_path) or not file_path.lower().endswith(".pdf"):
                logger.warning(f"Path {file_path} is not a valid PDF file. Skipping.")
                continue

            try:
                # Try enhanced PDF parser (sycamore/vision/fallback) for richer metadata
                try:
                    parsed = await enhanced_pdf_parser.parse(file_path)
                    content = parsed.get("text", "") or ""
                    pdf_metadata = parsed.get("structured", {}) or {}
                    # Flatten structured metadata for chunking context
                    if "page_count" in parsed.get("structured", {}):
                        pdf_metadata["page_count"] = parsed["structured"]["page_count"]
                except Exception:
                    # Fallback to basic PyMuPDF reader
                    content, pdf_metadata = await self._read_pdf(file_path)

                if not content.strip():
                    logger.warning(
                        f"No text content found in PDF {file_path}. Skipping."
                    )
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
                    **pdf_metadata,  # Include PDF-specific metadata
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
                    f"Successfully processed PDF {file_path} into {len(enhanced_chunks)} chunks using {self.chunking_config.strategy.value} strategy"
                )

            except Exception as e:
                logger.error(f"Error processing PDF file {file_path}: {e}")
                continue
