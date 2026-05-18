"""
Knowledge Framework Base Classes

This module re-exports the enhanced document model types and defines abstract
bases used across the knowledge system.
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable
import logging
from typing import Any

from pydantic import BaseModel, Field

# NOTE: Chunking interfaces moved to framework.knowledge.chunking to avoid circular imports
# Import directly from framework.knowledge.chunking instead
# Re-export the enhanced document model and related types
from framework.knowledge.base.document import (
    ContentType,
    Document as Document,
    DocumentMetadata,
    LayoutElement,
    ProcessingInfo,
)
from framework.knowledge.base.extractor import BaseContentExtractor, ContentElement, ExtractionQuality, ExtractionResult

# Re-export processing interfaces
from framework.knowledge.base.processor import (
    BaseDocumentProcessor,
    CompositeProcessor,
    ProcessingError,
    ProcessingResult,
    ProcessingStage,
)

logger = logging.getLogger(__name__)


class ChunkingResult(BaseModel):  # minimal fallback for type stability
    chunks: list[Document]
    original_length: int
    total_chunks: int
    avg_chunk_size: float
    semantic_coherence_score: float | None = None
    boundary_quality_score: float | None = None
    strategy_used: Any  # ChunkingStrategy - imported locally to avoid circular deps
    processing_time_ms: float
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class BaseKnowledgeSource(ABC):
    @abstractmethod
    async def load(self) -> AsyncGenerator[Document, None]:
        pass

    def _configure_chunking(
        self,
        chunking_config: Any | None,
        chunk_size: int,
        chunk_overlap: int,
        document_type: str,
    ) -> Any:
        """
        Helper method to configure chunking with shared parameter support.

        This eliminates code duplication across all source implementations.
        """
        if chunking_config:
            return chunking_config
        else:
            # Import here to avoid circular imports
            from framework.knowledge.chunking import get_document_type_config

            config = get_document_type_config(document_type)
            config.chunk_size = chunk_size
            config.chunk_overlap = chunk_overlap
            return config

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
        Per-item failures log a warning and leave that item's metadata unchanged.
        Batch-level failures (network, transport) log a warning and leave all items unchanged so
        chunking can proceed.

        Args:
            items_to_process: list of dicts each carrying at least content + identifier + metadata.
            content_key: dict key holding the text content to enrich.
            metadata_key: dict key holding the per-item metadata to merge enrichment results into.
            identifier_key: dict key whose value is used in log messages to identify the item.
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

        try:
            from framework.knowledge.enrichment import EnrichmentProcessor

            processor = EnrichmentProcessor(self.enrichment_schema)
            batch_items = [(item[content_key], context_builder(item)) for item in items_to_process]
            enrichment_results = await processor.enrich_batch(batch_items)

            for item, result in zip(items_to_process, enrichment_results, strict=False):
                if result["success"]:
                    item[metadata_key].update(result["metadata"])
                else:
                    logger.warning(f"Enrichment failed for {item.get(identifier_key)}: {result.get('warnings', [])}")

        except Exception as e:  # noqa: BLE001 — LLM enrichment; skip batch on failure so chunking still runs
            logger.warning(f"Batch enrichment failed, skipping: {e}")


class BaseEmbedder(ABC):
    async def initialize(self) -> None:
        """Optional async initialization hook for heavy models.
        Default is a no-op for embedders that initialize lazily.
        """
        return None

    @abstractmethod
    async def embed_documents(self, documents: list[str]) -> list[list[float]]:
        pass

    @abstractmethod
    async def embed_query(self, query: str) -> list[float]:
        pass

    async def embed_queries(self, queries: list[str]) -> list[list[float] | None]:
        """Embed several queries, preserving query-side ``input_type``.

        Distinct from ``embed_documents``: asymmetric models (Cohere,
        Voyage) must use the query input type, not the document one.
        The default fans out to ``embed_query`` concurrently; providers
        that support a single multi-input call should override this to
        collapse K round trips into one.
        """
        import asyncio

        embeddings: list[list[float] | None] = [None] * len(queries)
        indexed_queries = [(idx, query) for idx, query in enumerate(queries) if query and query.strip()]
        results = await asyncio.gather(*(self.embed_query(query) for _, query in indexed_queries))
        for (idx, _query), embedding in zip(indexed_queries, results, strict=True):
            embeddings[idx] = embedding
        return embeddings

    def get_embedding_dimension(self) -> int | None:
        """Return embedding dimensionality if known, else None."""
        return None


class BaseVectorDB(ABC):
    """
    Base vector database interface.

    Defines core operations for document storage and retrieval with vector embeddings.
    Implementations should support multi-vector fields for advanced retrieval.
    """

    @abstractmethod
    async def add_documents(
        self,
        documents: list[Document],
        embeddings: list[list[float]],
        title_embeddings: list[list[float]] | None = None,
        additional_field_embeddings: dict[str, list[list[float]]] | None = None,
    ):
        """Add documents with their embeddings to the vector database."""
        pass

    @abstractmethod
    async def add_document_chunks(
        self,
        document_id: str,
        chunks: list[Document],
        embeddings: list[list[float]],
        file_hash: str,
        s3_key: str,
        source_file: str,
        title_embeddings: list[list[float]] | None = None,
        additional_field_embeddings: dict[str, list[list[float]]] | None = None,
    ):
        """Add chunks for a specific document with file tracking."""
        pass

    @abstractmethod
    async def search(
        self,
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        query: str,
        **kwargs,
    ) -> list[tuple[Document, float]]:
        """Search for similar documents using vector similarity."""
        pass

    @abstractmethod
    async def document_count(self) -> int:
        """Get total number of documents/chunks in the database."""
        pass

    @abstractmethod
    async def document_exists(self, document_id: str) -> bool:
        """Check if a document exists by ID."""
        pass

    @abstractmethod
    async def delete_document_chunks(self, document_id: str) -> int:
        """Delete all chunks for a document. Returns count deleted."""
        pass

    @abstractmethod
    async def delete_by_metadata(self, metadata_filter: dict[str, Any]) -> int:
        """Delete chunks whose metadata matches the filter. Returns count deleted."""
        pass

    async def get_document_info(self, _document_id: str) -> dict[str, Any] | None:
        """Get document metadata (file_hash, chunk_count, etc.). Optional."""
        return None

    async def load(self, path: str):  # noqa: B027
        """Optional: Initialize/bootstrap the vector database."""
        pass


class BaseReranker(ABC):
    @abstractmethod
    async def rerank(self, query: str, documents: list[Document]) -> list[Document]:
        pass


class BaseQueryRewriter(ABC):
    @abstractmethod
    async def rewrite(self, query: str, history: list[dict[str, Any]] | None = None) -> str:
        pass


__all__ = [
    "Document",
    "LayoutElement",
    "ContentType",
    "DocumentMetadata",
    "ProcessingInfo",
    "BaseDocumentProcessor",
    "ProcessingResult",
    "ProcessingStage",
    "ProcessingError",
    "CompositeProcessor",
    "ChunkingResult",
    "BaseContentExtractor",
    "ContentElement",
    "ExtractionResult",
    "ExtractionQuality",
    "BaseKnowledgeSource",
    "BaseEmbedder",
    "BaseVectorDB",
    "BaseReranker",
    "BaseQueryRewriter",
]
