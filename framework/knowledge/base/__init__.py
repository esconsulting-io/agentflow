"""Knowledge framework base classes."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from framework.knowledge.document import Document as Document
from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from framework.knowledge.chunking import ChunkingConfig

logger = get_logger()


@dataclass(frozen=True)
class SourceDocument:
    """Canonical extracted document owned by a knowledge-source loader.

    ``content`` is the extracted text the loader chunked. ``local_path`` is set when the original file itself is the
    readable stored document; otherwise the extracted text is what the KB stores for reading.
    """

    source_file: str
    content: str
    local_path: Path | None = None


class SourceDocumentUnavailableError(RuntimeError):
    """Raised when a loader did not publish a source document for emitted chunks."""


class EnrichmentFailedError(RuntimeError):
    """A configured batch enrichment did not succeed for some items.

    ``failures`` maps each failed item's identifier to its error. Items that
    succeeded already carry their enrichment; failed items must not be indexed
    unenriched.
    """

    def __init__(self, failures: dict[str, str]):
        self.failures = failures
        summary = "; ".join(f"{identifier}: {error}" for identifier, error in failures.items())
        super().__init__(f"Metadata enrichment failed for {len(failures)} item(s): {summary}")


class BaseKnowledgeSource(ABC):
    def _initialize_source(
        self,
        chunking_config: ChunkingConfig,
        enrichment_schema: Any | None = None,
        kb_metadata: dict | None = None,
    ) -> None:
        from framework.knowledge.chunking import (  # noqa: PLC0415  # LAYER-1: framework.knowledge.base is on the parser-worker import path; a module-level chunking import loads the database/services stack (378 -> 1848 modules) in every worker
            DocumentSplitter,
        )

        self.enrichment_schema = enrichment_schema
        self.kb_metadata = kb_metadata or {}
        self.chunking_config = chunking_config
        self.chunker = DocumentSplitter.create_chunker(chunking_config)

    def _reset_source_documents(self) -> None:
        self._source_documents: dict[str, SourceDocument] = {}

    def _record_source_document(self, source_file: str, content: str) -> None:
        if not isinstance(source_file, str) or not source_file or source_file != source_file.strip():
            raise ValueError("source_file must be a non-empty trimmed string")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("source document content must be a non-empty string")

        self._publish_source_document(SourceDocument(source_file=source_file, content=content))

    def _record_local_source_document(self, source_file: str, local_path: str | Path, content: str) -> None:
        if not isinstance(source_file, str) or not source_file or source_file != source_file.strip():
            raise ValueError("source_file must be a non-empty trimmed string")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("source document content must be a non-empty string")
        path = Path(local_path)
        if not path.is_file():
            raise ValueError(f"source document path is not a file: {path}")
        self._publish_source_document(SourceDocument(source_file=source_file, content=content, local_path=path))

    def _publish_source_document(self, document: SourceDocument) -> None:
        source_documents = getattr(self, "_source_documents", None)
        if source_documents is None:
            source_documents = {}
            self._source_documents = source_documents

        existing = source_documents.get(document.source_file)
        if existing is not None and existing != document:
            raise ValueError(f"source document was published more than once for '{document.source_file}'")
        source_documents[document.source_file] = document

    def get_source_document(self, source_file: str) -> SourceDocument:
        source_documents = getattr(self, "_source_documents", {})
        document = source_documents.get(source_file)
        if document is None:
            raise SourceDocumentUnavailableError(
                f"knowledge source did not publish an extracted document for '{source_file}'"
            )
        return document

    @abstractmethod
    async def load(self) -> AsyncGenerator[Document, None]:
        pass

    async def _apply_batch_enrichment(
        self,
        items_to_process: list[dict[str, Any]],
        *,
        content_key: str = "content",
        metadata_key: str = "metadata",
        identifier_key: str = "path",
        build_context: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        """Run batch LLM enrichment over already-loaded items, merging results into each item's metadata.

        Skips when no enrichment schema is configured or there are no items.
        Enrichment was explicitly configured, so an item must not be indexed
        without it: after merging every successful result, any per-item failure
        raises ``EnrichmentFailedError`` naming the failed items, and a
        whole-batch failure (the processor's call raising after its own retries)
        propagates. Loaders that track documents individually catch the error
        and fail only those documents.

        Args:
            items_to_process: list of dicts each carrying at least content + identifier + metadata.
            content_key: dict key holding the text content to enrich.
            metadata_key: dict key holding the per-item metadata to merge enrichment results into.
            identifier_key: dict key whose value identifies the item in ``EnrichmentFailedError``.
            build_context: optional callable that maps an item dict to the context dict passed
                alongside its content into ``EnrichmentProcessor.enrich_batch``. Defaults to
                ``{"filename": item[identifier_key], "file_size": item[metadata_key]["file_size"]}``,
                which fits the file-based loaders.
        """
        if self.enrichment_schema is None or not items_to_process:
            return

        def _default_context(item: dict[str, Any]) -> dict[str, Any]:
            return {
                "filename": item[identifier_key],
                "file_size": item[metadata_key]["file_size"],
            }

        context_builder = build_context or _default_context

        from framework.knowledge.enrichment import (  # noqa: PLC0415  # LAYER-1: framework.knowledge.base is on the parser-worker import path; a module-level enrichment import loads the LLM/services stack (378 -> 2450 modules) in every worker
            EnrichmentProcessor,
        )

        processor = EnrichmentProcessor(self.enrichment_schema)
        batch_items = [(item[content_key], context_builder(item)) for item in items_to_process]
        enrichment_results = await processor.enrich_batch(batch_items)

        failures: dict[str, str] = {}
        for item, result in zip(items_to_process, enrichment_results, strict=True):
            if result["success"]:
                item[metadata_key].update(result["metadata"])
            else:
                warnings = result["warnings"]
                failures[item[identifier_key]] = "; ".join(warnings) if warnings else "no error detail returned"
        if failures:
            raise EnrichmentFailedError(failures)


__all__ = [
    "Document",
    "BaseKnowledgeSource",
    "EnrichmentFailedError",
    "SourceDocument",
    "SourceDocumentUnavailableError",
]
