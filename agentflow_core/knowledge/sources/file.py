from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncGenerator, Mapping
import contextlib
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING, Any
import zipfile

from agentflow_core.budget.errors import BudgetEnforcementUnavailable, BudgetLimitReached, RunBudgetReached
from agentflow_core.document_parsing.image_text_policy import ImageTextConfig, ImageTextExtractionError
from agentflow_core.document_parsing.native_parser import (
    extract_native_source_zip,
    run_native_parser,
    run_native_parser_bytes,
)
from agentflow_core.document_parsing.slide_errors import SlidePreparationError
from agentflow_core.knowledge.base import BaseKnowledgeSource, Document, EnrichmentFailedError
from agentflow_core.knowledge.chunking import (
    ChunkingOverrides,
    ChunkingStrategy,
    DocumentSplitter,
    resolve_chunking_config,
)
from agentflow_core.knowledge.metadata_extractor import extract_document_metadata
from agentflow_core.knowledge.source_files import verify_local_source_file
from agentflow_core.knowledge.sources.docx import read_docx
from agentflow_core.knowledge.sources.html_text import read_html
from agentflow_core.knowledge.sources.image_text_cache import ImageTextCache
from agentflow_core.knowledge.sources.pdf import read_pdf
from agentflow_core.knowledge.sources.pptx import read_powerpoint
from agentflow_core.knowledge.sources.slide_deck import prepare_slide_deck
from agentflow_core.knowledge.sources.xlsx import read_excel
from agentflow_core.knowledge.upload_staging import SUPPORTED_FILE_TYPES, save_temp_file

# Import from utils.py in the knowledge directory (not internals/)
from agentflow_core.knowledge.utils import get_document_type_from_extension
from agentflow_core.knowledge_errors import ChunkingError, IndexingError
from agentflow_core.llm.litellm_service import LLMRateLimitExceeded
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.storage.slide_asset_keys import ASSET_VERSION
from agentflow_core.utils.async_tasks import await_cancellation_safe

if TYPE_CHECKING:
    from agentflow_core.knowledge.source_files import SourceFileInput
    from agentflow_core.knowledge.sources.image_text_cache import ImageTextCache

logger = get_logger()
HTML_FILE_SUFFIXES = frozenset({".html", ".htm"})
STRUCTURED_FILE_SUFFIXES = frozenset({".docx", ".pdf", ".pptx", ".xls", ".xlsx"}) | HTML_FILE_SUFFIXES


async def extract_file_document(
    file_path: str,
    *,
    full_source: bool = False,
    image_text: ImageTextConfig | None = None,
    tenant_id: str | None = None,
    image_text_cache: ImageTextCache | None = None,
) -> tuple[str, dict, str]:
    """Extract a file's unchunked text, extractor metadata, and extension-derived document type."""
    ext = Path(file_path).suffix.lower()
    document_type = get_document_type_from_extension(ext)

    if ext in HTML_FILE_SUFFIXES:
        content, metadata = await read_html(file_path)
        return content, metadata, document_type
    if ext == ".docx":
        content, metadata = await read_docx(file_path)
        return content, metadata, document_type
    if ext == ".pdf":
        content, metadata = await read_pdf(
            file_path, image_text=image_text, tenant_id=tenant_id, image_text_cache=image_text_cache
        )
        return content, metadata, document_type
    if ext in {".xlsx", ".xls"}:
        content, metadata = await read_excel(file_path, max_rows=None if full_source else 1000)
        return content, metadata, document_type
    if ext == ".pptx":
        content, metadata = await read_powerpoint(file_path)
        return content, metadata, document_type

    content = await run_native_parser("knowledge_text", file_path, preserve_newlines=False)
    return content, {}, document_type


async def extract_file_bytes(content: bytes, *, source_name: str) -> str:
    """Extract KB-ingestion text from source bytes, owning temporary-file cleanup."""
    suffix = Path(source_name).suffix.lower()
    if suffix not in STRUCTURED_FILE_SUFFIXES:
        return await run_native_parser_bytes("knowledge_text", content, preserve_newlines=True)

    temp_path = await save_temp_file(content, suffix=suffix, prefix="kb_source_")
    try:
        text, _, _ = await extract_file_document(temp_path, full_source=True)
        return text
    finally:
        with contextlib.suppress(OSError):
            Path(temp_path).unlink()  # noqa: ASYNC240  # ASYNC-1[cancellation-cleanup]: unlink temp_path in finally synchronously so a re-cancel cannot leak it


_MAX_LOGGED_UNREADABLE_LOCATIONS = 50


def _image_text_receipt_key(image_text: Mapping[str, Any]) -> str:
    """Whole-page policies record one receipt per page; region policies one per image region."""
    return "pages" if image_text["version"] == "pdf-page-v1" else "regions"


def _warn_partly_unreadable_images(source_file: str, extraction_metadata: Mapping[str, Any]) -> None:
    """Log one warning for a file whose extracted image receipts include partly unreadable images."""
    image_text = extraction_metadata.get("image_text")
    if image_text is None:
        return
    receipt_key = _image_text_receipt_key(image_text)
    receipts = image_text[receipt_key]
    flagged = [receipt for receipt in receipts if receipt.get("partly_unreadable") is True]
    if not flagged:
        return
    location_keys = ("page_number",) if receipt_key == "pages" else ("page_number", "region_number")
    logger.warning(
        "Knowledge-base source has partly unreadable images",
        event="kb_image_partly_unreadable",
        data={
            "source_file": source_file,
            "partly_unreadable_image_count": len({receipt["image_sha256"] for receipt in flagged}),
            "distinct_image_count": len({receipt["image_sha256"] for receipt in receipts}),
            "locations": [
                {key: receipt[key] for key in location_keys} for receipt in flagged[:_MAX_LOGGED_UNREADABLE_LOCATIONS]
            ],
        },
    )


@dataclass(frozen=True)
class _SourceFile:
    """Stable document identity paired with the local file that supplies its bytes."""

    source_file: str
    local_path: str


def _source_path_status(path: str) -> tuple[bool, bool]:
    exists = os.path.isfile(path)
    return exists, exists and path.lower().endswith(".zip") and zipfile.is_zipfile(path)


class FileKnowledgeSource(BaseKnowledgeSource):
    """
    A knowledge source that loads and chunks text from local files using enhanced chunking strategies.

    Structured formats (PDF, DOCX, XLSX/XLS, PPTX, HTML) are extracted by their dedicated readers and
    contribute their extractor metadata; everything else is read as text.
    """

    def __init__(
        self,
        paths: list[str],
        chunking_overrides: ChunkingOverrides,
        enrichment_schema: Any | None = None,
        kb_metadata: dict | None = None,
        file_sources: Mapping[str, SourceFileInput] | None = None,
        image_text: ImageTextConfig | None = None,
        tenant_id: str | None = None,
        image_text_kb_id: str | None = None,
        kb_created_at: datetime | None = None,
        fail_on_extraction_error: bool = False,
    ):
        self.paths = paths
        self.enrichment_schema = enrichment_schema
        self.kb_metadata = kb_metadata or {}
        self.chunking_overrides = chunking_overrides
        # Retain extraction owners until the source files have been consumed and published.
        self._temp_dirs: list[tempfile.TemporaryDirectory] = []
        self.file_sources = file_sources
        self.extraction_errors: dict[str, str] = {}
        self.image_text = image_text
        self.tenant_id = tenant_id
        self.image_text_kb_id = image_text_kb_id
        self.kb_created_at = kb_created_at
        # A strict reindex rejects the whole snapshot on any unreadable file, so it stops at the first
        # one instead of enriching and chunking the rest first.
        self.fail_on_extraction_error = fail_on_extraction_error

    async def close(self) -> None:
        """Release retained archive files after the owning KB has finished using them."""

        def cleanup() -> None:
            while self._temp_dirs:
                self._temp_dirs[-1].cleanup()
                self._temp_dirs.pop()

        await await_cancellation_safe(asyncio.to_thread(cleanup))

    async def _extract_zip_files(self, paths: list[str]) -> list[_SourceFile]:
        """Expand files while preserving stable identities for archive members."""
        expanded_files: list[_SourceFile] = []

        for path in paths:
            source_identity = self.file_sources[path].source_file if self.file_sources is not None else path
            if self.file_sources is not None and path.lower().endswith(".zip"):
                raise ValueError("Managed archive members must be admitted separately before processing")
            exists, is_archive = await asyncio.to_thread(_source_path_status, path)
            if not exists:
                expanded_files.append(_SourceFile(source_file=source_identity, local_path=path))
                continue

            if is_archive:
                directory, extracted_paths = await extract_native_source_zip(
                    path, allowed_extensions=SUPPORTED_FILE_TYPES
                )
                self._temp_dirs.append(directory)
                temp_root = await asyncio.to_thread(Path(directory.name).resolve)
                for extracted_path in extracted_paths:
                    file_path = Path(extracted_path)
                    if file_path.name.startswith(".") or "__MACOSX" in file_path.parts:
                        continue
                    archive_member = file_path.relative_to(temp_root).as_posix()
                    expanded_files.append(
                        _SourceFile(
                            source_file=f"{source_identity}!/{archive_member}",
                            local_path=str(file_path),
                        )
                    )
            else:
                expanded_files.append(_SourceFile(source_file=source_identity, local_path=path))

        return expanded_files

    async def load(self) -> AsyncGenerator[Document, None]:
        """Load and chunk files, yielding Documents with batch enrichment."""
        self._reset_source_documents()
        self.extraction_errors.clear()
        operational_errors = self._operational_errors()
        expanded_files = await self._extract_zip_files(self.paths)

        files_to_process = []

        for source_file in expanded_files:
            file_path = source_file.local_path
            if not await asyncio.to_thread(os.path.isfile, file_path):
                if self.file_sources is not None:
                    self._record_extraction_error(source_file, "The source file is unavailable. Retry processing.")
                continue

            try:
                content, extraction_metadata, document_type = await self._extract(file_path)
            except operational_errors:
                raise
            except Exception as e:
                if self.file_sources is None:
                    raise IndexingError(
                        f"Failed to extract '{source_file.source_file}': {e}", document_path=file_path
                    ) from e
                message = (
                    str(e)
                    if isinstance(e, (ImageTextExtractionError, SlidePreparationError))
                    else "The file could not be read. Upload a valid copy."
                )
                logger.warning(
                    "Knowledge-base source extraction failed",
                    event="kb.source.extraction_failed",
                    data={
                        "source_file": source_file.source_file,
                        "error_type": type(e).__name__,
                        "error_message": message,
                    },
                )
                self._record_extraction_error(source_file, message, cause=e)
                continue

            if not content.strip():
                logger.warning(
                    f"No text content extracted from {source_file.source_file}. Skipping.", event="kb.source.no_text"
                )
                continue

            _warn_partly_unreadable_images(source_file.source_file, extraction_metadata)
            files_to_process.append(
                await self._file_to_process(source_file, content, extraction_metadata, document_type)
            )

        try:
            await self._apply_batch_enrichment(files_to_process, identifier_key="source_file")
        except EnrichmentFailedError as exc:
            for source_file, error in exc.failures.items():
                self._fail_document(
                    source_file,
                    f"Metadata enrichment failed: {redact_text(error)}. Retry processing.",
                    exc,
                )
            files_to_process = [item for item in files_to_process if item["source_file"] not in exc.failures]

        for file_data in files_to_process:
            source_file = file_data["source_file"]
            try:
                documents = await self._chunk_file(file_data)
            except ChunkingError as exc:
                self._fail_document(source_file, str(exc), exc)
                continue
            for document in documents:
                yield document

    def _operational_errors(self) -> tuple[type[Exception], ...]:
        """Image-transcription budget and rate-limit errors stop the whole load instead of failing one file."""
        if self.image_text is None:
            return ()

        return (
            BudgetEnforcementUnavailable,
            BudgetLimitReached,
            LLMRateLimitExceeded,
            RunBudgetReached,
        )

    def _record_extraction_error(
        self, source_file: _SourceFile, message: str, *, cause: Exception | None = None
    ) -> None:
        """Record a managed file's extraction error; a strict load stops on it instead."""
        self.extraction_errors[source_file.source_file] = message
        if self.fail_on_extraction_error:
            raise IndexingError(
                f"Failed to extract '{source_file.source_file}': {message}",
                document_path=source_file.local_path,
            ) from cause

    async def _extract(self, file_path: str) -> tuple[str, dict[str, Any], str]:
        """Extract one file's text, metadata and document type; managed slide decks use their prepared text."""
        content, extraction_metadata, document_type = await extract_file_document(
            file_path,
            full_source=True,
            image_text=self.image_text,
            tenant_id=self.tenant_id,
            image_text_cache=self._image_text_cache(file_path),
        )
        if Path(file_path).suffix.lower() == ".pptx" and self.file_sources is not None:
            content = await self._prepared_slide_text(file_path, self.file_sources[file_path], extraction_metadata)
        return content, extraction_metadata, document_type

    def _image_text_cache(self, file_path: str) -> ImageTextCache | None:
        """The image transcription cache for a managed PDF, when image text is enabled for this KB."""
        if (
            self.image_text is None
            or self.file_sources is None
            or self.image_text_kb_id is None
            or Path(file_path).suffix.lower() != ".pdf"
        ):
            return None

        if self.tenant_id is None:
            raise ValueError("Image transcription cache requires an explicit tenant")
        original = self.file_sources[file_path]
        verify_local_source_file(file_path, original)
        return ImageTextCache(
            tenant_id=self.tenant_id,
            kb_id=self.image_text_kb_id,
            source=original,
            config=self.image_text,
            expected_kb_created_at=self.kb_created_at,
        )

    async def _prepared_slide_text(
        self, file_path: str, original: SourceFileInput, extraction_metadata: dict[str, Any]
    ) -> str:
        """Return a managed deck's prepared slide text, recording each slide's span in ``extraction_metadata``."""
        if self.tenant_id is None:
            raise ValueError("Slide preparation requires an explicit tenant")
        original_hash = verify_local_source_file(file_path, original)
        deck = await prepare_slide_deck(self.tenant_id, original.object_key, original_hash, file_path=file_path)
        offset = 0
        spans = []
        for slide in deck.manifest.slides:
            length = len(slide.text())
            spans.append((slide.number, offset, offset + length))
            offset += length + 2
        extraction_metadata["slide_spans"] = spans
        extraction_metadata["slide_assets_version"] = ASSET_VERSION
        return deck.text

    async def _file_to_process(
        self, source_file: _SourceFile, content: str, extraction_metadata: dict[str, Any], document_type: str
    ) -> dict[str, Any]:
        """Build the enrichment/chunking record for one extracted file."""
        file_path = source_file.local_path
        page_spans = extraction_metadata.pop("image_text_page_spans", None)
        slide_spans = extraction_metadata.pop("slide_spans", None)
        if slide_spans is not None:
            page_spans = slide_spans
        metadata = {
            "source_type": document_type,
            "file_name": Path(source_file.source_file).name,
            "file_size": await asyncio.to_thread(os.path.getsize, file_path),
            "file_extension": Path(file_path).suffix.lower(),
            **extraction_metadata,
            **self.kb_metadata,
            "source_file": source_file.source_file,
        }
        if self.file_sources is not None:
            original = self.file_sources[file_path]
            metadata["file_name"] = original.original_filename
            if original.original_filename is not None:
                metadata["original_filename"] = original.original_filename
                if document_type == "pdf":
                    # Search displays title. The embedded PDF title is retained as document_title.
                    metadata["title"] = original.original_filename
            if original.size_bytes is not None:
                metadata["metadata_file_size"] = original.size_bytes
            if original.media_type is not None:
                metadata["media_type"] = original.media_type
        return {
            "path": file_path,
            "source_file": source_file.source_file,
            "content": content,
            "metadata": metadata,
            "document_type": document_type,
            "page_spans": page_spans,
        }

    def _fail_document(self, source_file: str, message: str, cause: Exception) -> None:
        """Fail one document: managed sources record a retryable source error; unmanaged builds stop."""
        if self.file_sources is None:
            raise IndexingError(f"Failed to process '{source_file}': {message}", document_path=source_file) from cause
        self.extraction_errors[source_file] = message
        logger.warning(
            "Knowledge-base source processing failed",
            event="kb.source.processing_failed",
            data={"source_file": source_file, "error_type": type(cause).__name__},
        )

    async def _chunk_file(self, file_data: dict[str, Any]) -> list[Document]:
        """Chunk one extracted file into indexable documents.

        Document metadata is extracted once from the whole file; paged files
        (PDF pages, slides) are then chunked page by page with that shared
        metadata.
        """
        source_file = file_data["source_file"]
        local_path = file_data["path"]
        file_data["metadata"]["source_file"] = source_file
        chunking_config = resolve_chunking_config(file_data["document_type"], self.chunking_overrides)
        if Path(local_path).suffix.lower() in HTML_FILE_SUFFIXES and self.chunking_overrides.strategy is None:
            chunking_config = chunking_config.model_copy(update={"strategy": ChunkingStrategy.MARKDOWN})
        chunker = DocumentSplitter.create_chunker(chunking_config)
        content = file_data["content"]
        document_metadata = await extract_document_metadata(local_path, content)
        segments = [(None, 0, len(content))] if file_data["page_spans"] is None else file_data["page_spans"]
        image_metadata = file_data["metadata"].get("image_text")
        receipts_by_page = defaultdict(list)
        if image_metadata is not None:
            receipt_key = _image_text_receipt_key(image_metadata)
            for receipt in image_metadata[receipt_key]:
                receipts_by_page[receipt["page_number"]].append(receipt)
        documents: list[Document] = []
        chunk_index = 0
        for page_number, start, end in segments:
            segment_metadata = file_data["metadata"]
            if image_metadata is not None:
                segment_metadata = {
                    **segment_metadata,
                    "image_text": {**image_metadata, receipt_key: receipts_by_page[page_number]},
                }
            chunks = await chunker.chunk_text_with_metadata(content[start:end], segment_metadata, document_metadata)
            for chunk in chunks:
                metadata = {
                    **chunk.metadata,
                    "source_file": source_file,
                    "chunking_strategy": chunking_config.strategy.value,
                    "token_count": chunk.token_count,
                    "character_count": chunk.character_count,
                }
                if page_number is not None:
                    metadata.update(page_number=page_number, chunk_index=chunk_index)
                    if file_data["document_type"] == "powerpoint":
                        metadata["slide_number"] = page_number
                    for key in ("chunk_position", "chunk_end_position"):
                        if key in metadata:
                            metadata[key] += start
                documents.append(
                    Document(
                        id=f"{chunk.id}:page-{page_number}" if page_number is not None else chunk.id,
                        content=chunk.content,
                        metadata=metadata,
                    )
                )
                chunk_index += 1
        if file_data["page_spans"] is not None or Path(local_path).suffix.lower() in HTML_FILE_SUFFIXES:
            self._record_source_document(source_file, content)
        else:
            self._record_local_source_document(source_file, local_path, content)
        return documents
