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
from framework.utils.timeout_utils import run_with_timeout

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
        """Extract zip files and return expanded list of file paths."""
        expanded_paths = []
        
        for path in paths:
            if not os.path.isfile(path):
                expanded_paths.append(path)
                continue
                
            # API verified: zipfile from Python stdlib
            if path.lower().endswith('.zip') and zipfile.is_zipfile(path):
                temp_dir = tempfile.mkdtemp(prefix="kb_zip_")
                self._temp_dirs.append(temp_dir)
                
                with zipfile.ZipFile(path, 'r') as zip_ref:
                    zip_ref.extractall(temp_dir)
                
                for root, dirs, files in os.walk(temp_dir):
                    for file in files:
                        if file.startswith('.') or '__MACOSX' in root:
                            continue
                        file_path = os.path.join(root, file)
                        expanded_paths.append(file_path)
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
                pass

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
        with open(file_path, encoding="utf-8") as f:
            return await run_with_timeout(
                f.read,
                timeout_type="general",
                wrap_errors=False,
            )

    async def load(self) -> AsyncGenerator[Document, None]:
        """Load and chunk files, yielding Documents with batch enrichment."""
        expanded_paths = self._extract_zip_files(self.paths)
        
        files_to_process = []
        
        for file_path in expanded_paths:
            if not os.path.isfile(file_path):
                continue

            content = await self._load_file_with_appropriate_handler(file_path)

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

        if self.enrichment_schema and files_to_process:
            from framework.knowledge.enrichment import EnrichmentProcessor
            
            processor = EnrichmentProcessor(self.enrichment_schema)
            
            batch_items = [
                (
                    file_data["content"],
                    {"filename": file_data["path"], "file_size": file_data["metadata"]["file_size"]}
                )
                for file_data in files_to_process
            ]
            
            enrichment_results = await processor.enrich_batch(batch_items)
            
            for file_data, result in zip(files_to_process, enrichment_results):
                if result["success"]:
                    file_data["metadata"].update(result["metadata"])

        for file_data in files_to_process:
            chunks = await self.chunker.chunk_text_with_metadata(
                file_data["content"],
                file_data["path"],
                file_data["metadata"],
                enable_llm_enrichment=bool(self.enrichment_schema)
            )

            for chunk in chunks:
                yield Document(id=chunk.id, content=chunk.content, metadata=chunk.metadata)
