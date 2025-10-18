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
        """Load and chunk PDF files, yielding Documents with batch enrichment."""
        # Step 1: Load all files and prepare metadata
        files_to_process = []
        
        for file_path in self.paths:
            if not os.path.isfile(file_path) or not file_path.lower().endswith(".pdf"):
                logger.warning(f"Path {file_path} is not a valid PDF file. Skipping.")
                continue

            try:
                # Try enhanced PDF parser, fallback to basic
                try:
                    parsed = await enhanced_pdf_parser.parse(file_path)
                    content = parsed.get("text", "") or ""
                    pdf_metadata = parsed.get("structured", {}) or {}
                except Exception as e:
                    logger.debug(f"Enhanced PDF parser unavailable for {file_path}, using basic parser: {e}")
                    content, pdf_metadata = await self._read_pdf(file_path)

                if not content.strip():
                    logger.warning(f"No text content found in PDF {file_path}. Skipping.")
                    continue

                # Build metadata
                metadata = {
                    "source_file": file_path,
                    "source_type": "pdf",
                    "last_modified": os.path.getmtime(file_path),
                    "file_size": os.path.getsize(file_path),
                    "file_extension": ".pdf",
                    **pdf_metadata,
                    **self.kb_metadata,
                }

                files_to_process.append({
                    "path": file_path,
                    "content": content,
                    "metadata": metadata,
                })

            except Exception as e:
                logger.error(f"Error loading PDF file {file_path}: {e}")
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
                chunks = await self.chunker.chunk_text_with_metadata(
                    file_data["content"],
                    file_data["path"],
                    file_data["metadata"],
                    enable_llm_enrichment=self.enable_llm_enrichment
                )

                for chunk in chunks:
                    yield Document(id=chunk.id, content=chunk.content, metadata=chunk.metadata)

            except Exception as e:
                logger.error(f"Error processing PDF file {file_data['path']}: {e}")
                continue
