from collections.abc import AsyncGenerator
import contextlib
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any
import zipfile

from framework.knowledge.base import BaseKnowledgeSource, Document
from framework.knowledge.chunking import (
    ChunkingOverrides,
    DocumentSplitter,
    resolve_chunking_config,
)
from framework.knowledge.exceptions import IndexingError

# Import from utils.py in the knowledge directory (not internals/)
from framework.knowledge.utils import get_document_type_from_extension
from framework.logging.enhanced_logger import get_logger
from framework.utils.file_utils import SUPPORTED_FILE_TYPES, safe_extract_zip, save_temp_file
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()
STRUCTURED_FILE_SUFFIXES = frozenset({".docx", ".pdf", ".pptx", ".xls", ".xlsx"})


async def extract_file_document(file_path: str, *, full_source: bool = False) -> tuple[str, dict, str]:
    """Extract a file's unchunked text, extractor metadata, and extension-derived document type."""
    ext = Path(file_path).suffix.lower()
    document_type = get_document_type_from_extension(ext)

    if ext == ".docx":
        # Reader modules are imported lazily on purpose: they pull heavy third-party
        # parser dependencies (PyMuPDF, pandas/openpyxl, python-docx, python-pptx),
        # and staying lazy keeps module import cheap for every process that never
        # parses that format. Framework-internal and stdlib imports live at module top.
        from framework.knowledge.sources.docx import read_docx

        content, metadata = await read_docx(file_path)
        return content, metadata, document_type
    if ext == ".pdf":
        from framework.knowledge.sources.pdf import read_pdf

        content, metadata = await read_pdf(file_path)
        return content, metadata, document_type
    if ext in {".xlsx", ".xls"}:
        from framework.knowledge.sources.xlsx import read_excel

        content, metadata = await read_excel(file_path, max_rows=None if full_source else 1000)
        return content, metadata, document_type
    if ext == ".pptx":
        from framework.knowledge.sources.pptx import read_powerpoint

        content, metadata = await read_powerpoint(file_path)
        return content, metadata, document_type

    content = await run_with_timeout(
        Path(file_path).read_text,
        encoding="utf-8",
        timeout_type="general",
        wrap_errors=False,
    )
    return content, {}, document_type


async def extract_file_text(file_path: str, *, full_source: bool = False) -> str:
    """Extract the same unchunked text used when a file enters a KB."""
    content, _, _ = await extract_file_document(file_path, full_source=full_source)
    return content


async def extract_file_bytes(content: bytes, *, source_name: str) -> str:
    """Extract KB-ingestion text from source bytes, owning temporary-file cleanup."""
    suffix = Path(source_name).suffix.lower()
    if suffix not in STRUCTURED_FILE_SUFFIXES:
        return content.decode("utf-8")

    temp_path = await save_temp_file(content, suffix=suffix, prefix="kb_source_")
    try:
        return await extract_file_text(temp_path, full_source=True)
    finally:
        with contextlib.suppress(OSError):
            Path(temp_path).unlink()


@dataclass(frozen=True)
class _SourceFile:
    """Stable document identity paired with the local file that supplies its bytes."""

    source_file: str
    local_path: str


class FileKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads and chunks text from local files using enhanced chunking strategies.

    Structured formats (PDF, DOCX, XLSX/XLS, PPTX) are extracted by their dedicated readers and
    contribute their extractor metadata; everything else is read as text.
    """

    def __init__(
        self,
        paths: list[str],
        chunking_overrides: ChunkingOverrides,
        enrichment_schema: Any | None = None,
        kb_metadata: dict | None = None,
    ):
        self.paths = paths
        self.enrichment_schema = enrichment_schema
        self.kb_metadata = kb_metadata or {}
        self.chunking_overrides = chunking_overrides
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

                for file_path in safe_extract_zip(path, temp_dir, allowed_extensions=SUPPORTED_FILE_TYPES):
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
        for temp_dir in self._temp_dirs:
            with contextlib.suppress(Exception):
                shutil.rmtree(temp_dir)

    async def load(self) -> AsyncGenerator[Document, None]:
        """Load and chunk files, yielding Documents with batch enrichment."""
        self._reset_source_documents()
        expanded_files = self._extract_zip_files(self.paths)

        files_to_process = []

        for source_file in expanded_files:
            file_path = source_file.local_path
            if not os.path.isfile(file_path):
                continue

            try:
                content, extraction_metadata, document_type = await extract_file_document(file_path)
            except Exception as e:
                raise IndexingError(
                    f"Failed to extract '{source_file.source_file}': {e}", document_path=file_path
                ) from e

            if not content.strip():
                logger.warning(f"No text content extracted from {source_file.source_file}. Skipping.")
                continue

            metadata = {
                "source_type": document_type,
                "file_name": Path(file_path).name,
                "last_modified": os.path.getmtime(file_path),
                "file_size": os.path.getsize(file_path),
                "file_extension": Path(file_path).suffix.lower(),
                **extraction_metadata,
                **self.kb_metadata,
                "source_file": source_file.source_file,
            }

            files_to_process.append(
                {
                    "path": file_path,
                    "source_file": source_file.source_file,
                    "content": content,
                    "metadata": metadata,
                    "document_type": document_type,
                }
            )

        await self._apply_batch_enrichment(files_to_process)

        for file_data in files_to_process:
            source_file = file_data["source_file"]
            local_path = file_data["path"]
            file_data["metadata"]["source_file"] = source_file
            self._record_local_source_document(source_file, local_path)
            chunking_config = resolve_chunking_config(file_data["document_type"], self.chunking_overrides)
            chunker = DocumentSplitter.create_chunker(chunking_config)
            chunks = await chunker.chunk_text_with_metadata(
                file_data["content"],
                local_path,
                file_data["metadata"],
                enable_llm_enrichment=False,
            )

            for chunk in chunks:
                yield Document(
                    id=chunk.id,
                    content=chunk.content,
                    metadata={
                        **chunk.metadata,
                        "source_file": source_file,
                        "chunking_strategy": chunking_config.strategy.value,
                        "token_count": chunk.token_count,
                        "character_count": chunk.character_count,
                    },
                )
