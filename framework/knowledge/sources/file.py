import asyncio
import logging
import os
import tempfile
import zipfile
from collections.abc import AsyncGenerator
from typing import Any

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
        chunking_config: ChunkingConfig,
        enrichment_schema: Any | None = None,
        kb_metadata: dict | None = None,
    ):
        self.paths = paths
        self.enrichment_schema = enrichment_schema
        self.kb_metadata = kb_metadata or {}
        self.chunking_config = chunking_config
        self.chunker = DocumentSplitter.create_chunker(chunking_config)
        self._temp_dirs = []  # Track temp directories for cleanup

    def _extract_zip_files(self, paths: list[str]) -> list[str]:
        """
        Extract zip files and return expanded list of file paths.
        
        Args:
            paths: List of file paths that may include zip files
            
        Returns:
            Expanded list with zip contents extracted
        """
        expanded_paths = []
        
        for path in paths:
            if not os.path.isfile(path):
                expanded_paths.append(path)
                continue
                
            # Check if it's a zip file
            if path.lower().endswith('.zip') and zipfile.is_zipfile(path):
                try:
                    # Create temp directory for extraction
                    temp_dir = tempfile.mkdtemp(prefix="kb_zip_")
                    self._temp_dirs.append(temp_dir)
                    
                    # Extract zip file
                    with zipfile.ZipFile(path, 'r') as zip_ref:
                        zip_ref.extractall(temp_dir)
                    
                    # Find all extracted files
                    for root, dirs, files in os.walk(temp_dir):
                        for file in files:
                            # Skip hidden files and __MACOSX
                            if file.startswith('.') or '__MACOSX' in root:
                                continue
                            file_path = os.path.join(root, file)
                            expanded_paths.append(file_path)
                    
                    logger.info(f"Extracted {len(expanded_paths)} files from zip: {os.path.basename(path)}")
                    
                except Exception as e:
                    logger.error(f"Error extracting zip file {path}: {e}")
                    # If extraction fails, add original path (will likely fail later)
                    expanded_paths.append(path)
            else:
                expanded_paths.append(path)
        
        return expanded_paths

    def __del__(self):
        """Cleanup temporary directories created for zip extraction."""
        import shutil
        for temp_dir in self._temp_dirs:
            try:
                shutil.rmtree(temp_dir)
            except Exception:
                pass  # Ignore cleanup errors

    async def _load_file_with_appropriate_handler(self, file_path: str) -> str:
        """
        Load file content using appropriate handler based on extension.
        
        For structured files like DOCX/PDF, delegate to specialized handlers.
        For plain text, read directly.
        """
        ext = os.path.splitext(file_path)[1].lower()
        
        # Delegate to specialized handlers for structured formats
        if ext == '.docx':
            from framework.knowledge.sources.docx import DocxKnowledgeSource
            source = DocxKnowledgeSource(
                paths=[file_path],
                chunking_config=self.chunking_config,
                enrichment_schema=None,  # We'll handle enrichment at the batch level
            )
            content, _ = await source._read_docx(file_path)
            return content
        
        elif ext == '.pdf':
            from framework.knowledge.sources.pdf import PdfKnowledgeSource
            source = PdfKnowledgeSource(
                paths=[file_path],
                chunking_config=self.chunking_config,
                enrichment_schema=None,
            )
            content, _ = await source._read_pdf(file_path)
            return content
        
        # Default: read as plain text
        loop = asyncio.get_running_loop()
        with open(file_path, encoding="utf-8") as f:
            return await loop.run_in_executor(None, f.read)

    async def load(self) -> AsyncGenerator[Document, None]:
        """Load and chunk files, yielding Documents with batch enrichment."""
        # Step 0: Extract zip files if any
        expanded_paths = self._extract_zip_files(self.paths)
        
        # Step 1: Load all files and prepare metadata
        files_to_process = []
        
        for file_path in expanded_paths:
            if not os.path.isfile(file_path):
                logger.warning(f"Path {file_path} does not exist or is not a file. Skipping.")
                continue

            try:
                # Read file using appropriate handler
                content = await self._load_file_with_appropriate_handler(file_path)

                # Build metadata
                metadata = {
                    "source_file": file_path,
                    "source_type": get_document_type_from_extension(os.path.splitext(file_path)[1].lower()),
                    "last_modified": os.path.getmtime(file_path),
                    "file_size": os.path.getsize(file_path),
                    "file_extension": os.path.splitext(file_path)[1].lower(),
                    **self.kb_metadata,
                }

                files_to_process.append({
                    "path": file_path,
                    "content": content,
                    "metadata": metadata,
                })

            except Exception as e:
                logger.error(f"Error loading file {file_path}: {e}")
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
                    enable_llm_enrichment=bool(self.enrichment_schema)
                )
                
                logger.info(f"Chunker returned {len(chunks)} chunks for {file_data['path']}")

                for chunk in chunks:
                    yield Document(id=chunk.id, content=chunk.content, metadata=chunk.metadata)

            except Exception as e:
                logger.error(f"Error processing file {file_data['path']}: {e}", exc_info=True)
                continue
