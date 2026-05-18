"""
Hybrid search mixin providing shared hybrid search functionality.

This mixin can be used by any vector database implementation to provide
consistent hybrid search behavior combining semantic and keyword search.
"""

from abc import abstractmethod
import asyncio
import logging
from typing import Literal

from framework.knowledge.base import Document
from framework.knowledge.mixins.context_expansion import (
    enrich_context_source_metadata,
    expand_context_window,
)
from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin
from framework.knowledge.mixins.result_fusion import ReciprocalRankFusion
from framework.knowledge.mixins.scoring import (
    apply_freshness_boost,
    enrich_with_source_metadata,
)

logger = logging.getLogger(__name__)


class HybridSearchMixin(MetadataFilterMixin):
    """
    Mixin providing shared hybrid search functionality for vector databases.

    This mixin handles:
    - Keyword search abstraction (implemented by vector database)
    - Result fusion strategies
    - Context window expansion
    - Consistent search behavior across implementations

    Vector database implementations should inherit from this mixin and implement
    the abstract methods for semantic and keyword search.
    """

    def __init__(self):
        super().__init__()
        self.fusion_strategy = ReciprocalRankFusion()

    @abstractmethod
    async def _semantic_search(
        self,
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        metadata_filters: dict | None = None,
        filters_sql: str | None = None,
        title_alpha: float | None = None,
        field_alphas: dict[str, float] | None = None,
        query_title_embedding: list[float] | None = None,
        query_field_embeddings: dict[str, list[float]] | None = None,
    ) -> list[tuple[Document, float]]:
        """Perform semantic search using vector similarity."""
        pass

    @abstractmethod
    async def _keyword_search(
        self, query: str, top_k: int, metadata_filters: dict | None = None, filters_sql: str | None = None
    ) -> list[tuple[Document, float]]:
        """Perform keyword search using FTS/BM25."""
        pass

    @abstractmethod
    async def fetch_document_by_id(self, doc_id: str) -> Document | None:
        """Fetch a Document object from the database by ID."""
        pass

    async def hybrid_search(
        self,
        query_embedding: list[float],
        query: str,
        top_k: int,
        threshold: float,
        search_type: Literal["semantic", "keyword", "hybrid"] = "hybrid",
        context_window: int = 0,
        metadata_filters: dict | None = None,
        filters_sql: str | None = None,
        alpha: float | None = None,
        rrf_k: int | None = None,
        freshness_boost: bool | None = None,
        freshness_half_life_days: float | None = None,
        title_alpha: float | None = None,
        query_title_embedding: list[float] | None = None,
        field_alphas: dict[str, float] | None = None,
        query_field_embeddings: dict[str, list[float]] | None = None,
    ) -> list[tuple[Document, float]]:
        """
        Perform hybrid search combining semantic and keyword search.

        Args:
            query_embedding: Query vector embedding
            query: Query string
            top_k: Number of results to return
            threshold: Minimum similarity threshold for semantic results
            search_type: Type of search to perform
            context_window: Number of surrounding chunks to include
            metadata_filters: Optional metadata filters
            alpha: Hybrid balance (0=keyword, 1=semantic)
            rrf_k: RRF k parameter
            freshness_boost: Enable freshness boosting
            freshness_half_life_days: Half-life for freshness decay
            title_alpha: Weight for title embeddings (handled by PGVector in SQL)
            query_title_embedding: Embedding for title search (handled by PGVector in SQL)
            field_alphas: Weights for field embeddings
            query_field_embeddings: Embeddings for field search

        Returns:
            List of (document, score) tuples
        """
        if search_type == "semantic":
            results = await self._semantic_search(
                query_embedding,
                top_k,
                threshold,
                metadata_filters,
                filters_sql=filters_sql,
                title_alpha=title_alpha,
                field_alphas=field_alphas,
                query_title_embedding=query_title_embedding,
                query_field_embeddings=query_field_embeddings,
            )
        elif search_type == "keyword":
            results = await self._keyword_search(query, top_k, metadata_filters, filters_sql=filters_sql)
        else:  # hybrid
            results = await self._execute_hybrid_search(
                query_embedding=query_embedding,
                query=query,
                top_k=top_k,
                threshold=threshold,
                metadata_filters=metadata_filters,
                filters_sql=filters_sql,
                alpha=alpha,
                rrf_k=rrf_k,
                title_alpha=title_alpha,
                query_title_embedding=query_title_embedding,
                field_alphas=field_alphas,
                query_field_embeddings=query_field_embeddings,
            )

        # Apply freshness boosting if enabled
        if freshness_boost:
            half_life = freshness_half_life_days or 30.0
            results = apply_freshness_boost(results, half_life)

        # Apply context window expansion
        if context_window > 0:
            results = await expand_context_window(
                results,
                context_window,
                chunk_fetcher=self,  # self implements the ChunkFetcher protocol
            )
            results = enrich_context_source_metadata(results)

        # Sort deterministically and limit
        results.sort(key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))))

        if context_window > 0:
            return results
        return results[:top_k]

    async def _execute_hybrid_search(
        self,
        query_embedding: list[float],
        query: str,
        top_k: int,
        threshold: float,
        metadata_filters: dict | None,
        filters_sql: str | None,
        alpha: float | None,
        rrf_k: int | None,
        title_alpha: float | None,
        query_title_embedding: list[float] | None,
        field_alphas: dict[str, float] | None,
        query_field_embeddings: dict[str, list[float]] | None,
    ) -> list[tuple[Document, float]]:
        """Execute hybrid search with both semantic and keyword."""
        # Run both searches in parallel. Per-field embedding blending is folded
        # into the single index-eligible semantic candidate pass (no extra
        # full-scan field queries).
        semantic_task = self._semantic_search(
            query_embedding,
            top_k,
            threshold,
            metadata_filters,
            filters_sql=filters_sql,
            title_alpha=title_alpha,
            field_alphas=field_alphas,
            query_title_embedding=query_title_embedding,
            query_field_embeddings=query_field_embeddings,
        )
        keyword_task = self._keyword_search(query, top_k, metadata_filters, filters_sql=filters_sql)
        semantic_results, keyword_results = await asyncio.gather(semantic_task, keyword_task)

        # Fuse results with RRF
        results = self.fusion_strategy.fuse(semantic_results, keyword_results, alpha=alpha, rrf_k=rrf_k)

        # Enrich with source metadata
        try:
            results = enrich_with_source_metadata(
                results,
                semantic_results,
                keyword_results,
                get_doc_id_fn=self._get_doc_id if hasattr(self, "_get_doc_id") else None,
            )
        except Exception as e:
            logger.error(f"Error enriching search results with source metadata: {e}", exc_info=True)
            raise

        return results
