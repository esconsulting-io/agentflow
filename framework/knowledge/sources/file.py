from collections.abc import AsyncGenerator
import contextlib
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import tempfile
from typing import Any
import zipfile

from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import (
    ChunkingConfig,
    DocumentSplitter,
)

# Import from utils.py in the knowledge directory (not internals/)
from framework.knowledge.utils import get_document_type_from_extension
from framework.utils.file_utils import safe_extract_zip
from framework.utils.timeout_utils import run_with_timeout

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _SourceFile:
    """Stable document identity paired with the local file that supplies its bytes."""

    source_file: str
    local_path: str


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

    def _extract_zip_files(self, paths: list[str]) -> list[_SourceFile]:
        """Expand files while preserving stable identities for archive members."""
        expanded_files: list[_SourceFile] = []

        for path in paths:
            if not os.path.isfile(path):
                expanded_files.append(_SourceFile(source_file=path, local_path=path))
                continue

            # API verified: zipfile from Python stdlib
            if path.lower().endswith(".zip") and zipfile.is_zipfile(path):
                temp_dir = tempfile.mkdtemp(prefix="kb_zip_")
                self._temp_dirs.append(temp_dir)
                temp_root = Path(temp_dir).resolve()

                for file_path in safe_extract_zip(path, temp_dir):
                    if file_path.name.startswith(".") or "__MACOSX" in file_path.parts:
                        continue
                    archive_member = file_path.relative_to(temp_root).as_posix()
                    expanded_files.append(
                        _SourceFile(
                            source_file=f"{path}!/{archive_member}",
                            local_path=str(file_path),
                        )
                    )
            else:
                expanded_files.append(_SourceFile(source_file=path, local_path=path))

        return expanded_files

    def __del__(self):
        """Cleanup temporary directories created for zip extraction."""
        import shutil

        for temp_dir in self._temp_dirs:
            with contextlib.suppress(Exception):
                shutil.rmtree(temp_dir)

    async def _load_file_with_appropriate_handler(self, file_path: str) -> str:
        """
        Load file content using appropriate handler based on extension.

        For structured files like DOCX/PDF, delegate to specialized handlers.
        For plain text, read directly.
        """
        ext = os.path.splitext(file_path)[1].lower()

        # Delegate to specialized handlers for structured formats
        if ext == ".docx":
            from framework.knowledge.sources.docx import DocxKnowledgeSource

            source = DocxKnowledgeSource(
                paths=[file_path],
                chunking_config=self.chunking_config,
                enrichment_schema=None,  # We'll handle enrichment at the batch level
            )
            content, _ = await source._read_docx(file_path)
            return content

        elif ext == ".pdf":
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
        self._reset_source_documents()
        expanded_files = self._extract_zip_files(self.paths)

        files_to_process = []

        for source_file in expanded_files:
            file_path = source_file.local_path
            if not os.path.isfile(file_path):
                continue

            content = await self._load_file_with_appropriate_handler(file_path)

            metadata = {
                "source_type": get_document_type_from_extension(os.path.splitext(file_path)[1].lower()),
                "last_modified": os.path.getmtime(file_path),
                "file_size": os.path.getsize(file_path),
                "file_extension": os.path.splitext(file_path)[1].lower(),
                **self.kb_metadata,
                "source_file": source_file.source_file,
            }

            files_to_process.append(
                {
                    "path": file_path,
                    "source_file": source_file.source_file,
                    "content": content,
                    "metadata": metadata,
                }
            )

        await self._apply_batch_enrichment(files_to_process)

        for file_data in files_to_process:
            source_file = file_data["source_file"]
            local_path = file_data["path"]
            file_data["metadata"]["source_file"] = source_file
            self._record_local_source_document(source_file, local_path)
            chunks = await self.chunker.chunk_text_with_metadata(
                file_data["content"],
                local_path,
                file_data["metadata"],
                enable_llm_enrichment=False,
            )

            for chunk in chunks:
                chunk.metadata["source_file"] = source_file
                yield Document(id=chunk.id, content=chunk.content, metadata=chunk.metadata)
