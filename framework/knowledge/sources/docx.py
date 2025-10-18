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
                    metadata["has_headers"] = any(p.text.strip() for p in section.header.paragraphs)
                if section.footer.paragraphs:
                    metadata["has_footers"] = any(p.text.strip() for p in section.footer.paragraphs)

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
        Reads DOCX files from the specified paths, extracts text, chunks using enhanced strategies, and yields Documents with batch enrichment.
        """
        # Step 1: Load all files and prepare metadata
        files_to_process = []
        
        for file_path in self.paths:
            if not os.path.isfile(file_path) or not file_path.lower().endswith(".docx"):
                logger.warning(f"Path {file_path} is not a valid DOCX file. Skipping.")
                continue

            try:
                # Read DOCX asynchronously
                content, docx_metadata = await self._read_docx(file_path)

                if not content.strip():
                    logger.warning(f"No text content found in DOCX {file_path}. Skipping.")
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
                from pathlib import Path as _Path

                if self.kb_metadata:
                    chunking_metadata.update(self.kb_metadata)

                files_to_process.append({
                    "path": file_path,
                    "content": content,
                    "metadata": chunking_metadata,
                })

            except Exception as e:
                logger.error(f"Error loading DOCX file {file_path}: {e}")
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
                                enhanced_doc.quality_metrics.dict() if enhanced_doc.quality_metrics else None
                            ),
                            "chunking_strategy": self.chunking_config.strategy.value,
                            "token_count": (
                                enhanced_doc.quality_metrics.token_count if enhanced_doc.quality_metrics else None
                            ),
                            "character_count": (
                                enhanced_doc.quality_metrics.character_count if enhanced_doc.quality_metrics else None
                            ),
                        },
                    )

            except Exception as e:
                logger.error(f"Error processing DOCX file {file_data['path']}: {e}")
                continue
