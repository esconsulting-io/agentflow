"""Knowledge framework base classes."""

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable
import logging
from typing import Any

from framework.knowledge.base.document import Document as Document

logger = logging.getLogger(__name__)


class BaseKnowledgeSource(ABC):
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


__all__ = [
    "Document",
    "BaseKnowledgeSource",
    "BaseEmbedder",
]
