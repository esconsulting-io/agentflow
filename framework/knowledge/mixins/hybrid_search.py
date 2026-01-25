"""
Hybrid search mixin providing shared hybrid search functionality.

This mixin can be used by any vector database implementation to provide
consistent hybrid search behavior combining semantic and keyword search.
"""

import asyncio
import logging
from abc import abstractmethod
from typing import Any, Literal

from framework.knowledge.base import Document
from framework.knowledge.mixins.context_expansion import (
    enrich_context_source_metadata,
    expand_context_window,
)
from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin
from framework.knowledge.mixins.result_fusion import ReciprocalRankFusion
from framework.knowledge.mixins.scoring import (
    apply_freshness_boost,
    blend_field_scores,
    blend_title_scores,
    enrich_with_source_metadata,
    normalize_field_alphas,
)
from framework.knowledge.search_config import distance_to_similarity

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
        self.doc_content_map: dict[str, str] = {}
        self.source_doc_map: dict[str, list[Document]] = {}

    @abstractmethod
    async def _semantic_search(
        self,
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        metadata_filters: dict | None = None,
        filters_sql: str | None = None,
    ) -> list[tuple[Document, float]]:
        """Perform semantic search using vector similarity."""
        pass

    @abstractmethod
    async def _keyword_search(
        self, query: str, top_k: int, metadata_filters: dict | None = None
    ) -> list[tuple[Document, float]]:
        """Perform keyword search using FTS/BM25."""
        pass

    @abstractmethod
    async def fetch_document_by_id(self, doc_id: str) -> Document:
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
            title_alpha: Weight for title embeddings
            query_title_embedding: Embedding for title search
            field_alphas: Weights for field embeddings
            query_field_embeddings: Embeddings for field search

        Returns:
            List of (document, score) tuples
        """
        if search_type == "semantic":
            results = await self._semantic_search(
                query_embedding, top_k, threshold, metadata_filters, filters_sql=filters_sql
            )
            # Fallback to keyword if semantic returns nothing
            if not results:
                results = await self._keyword_search(query, top_k, metadata_filters)
        elif search_type == "keyword":
            results = await self._keyword_search(query, top_k, metadata_filters)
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
                source_doc_map=self.source_doc_map,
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
        # Run both searches in parallel
        semantic_task = self._semantic_search(
            query_embedding, top_k, threshold, metadata_filters, filters_sql=filters_sql
        )
        keyword_task = self._keyword_search(query, top_k, metadata_filters)
        semantic_results, keyword_results = await asyncio.gather(semantic_task, keyword_task)

        # Apply title embedding blending if configured
        if title_alpha is not None:
            semantic_results = self._apply_title_blending(
                semantic_results, query_embedding, query_title_embedding, title_alpha, top_k
            )

        # Apply per-field embedding blending if configured
        if field_alphas:
            semantic_results = await self._apply_field_blending(
                semantic_results, query_embedding, field_alphas, query_field_embeddings,
                top_k, metadata_filters, filters_sql
            )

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

    def _apply_title_blending(
        self,
        semantic_results: list[tuple[Document, float]],
        query_embedding: list[float],
        query_title_embedding: list[float] | None,
        title_alpha: float,
        top_k: int,
    ) -> list[tuple[Document, float]]:
        """Apply title embedding blending to semantic results."""
        if not hasattr(self, "title_index") or self.title_index is None:
            return semantic_results
        
        try:
            import numpy as np

            query_title_emb = query_title_embedding or query_embedding
            q_arr = np.array([query_title_emb], dtype=np.float32)
            distances, faiss_ids = self.title_index.search(q_arr, top_k * 2)
            
            title_scores = {}
            for fid, dist in zip(faiss_ids[0], distances[0], strict=False):
                if fid != -1:
                    doc = self.doc_map.get(int(fid)) if hasattr(self, "doc_map") else None
                    if doc is not None:
                        title_scores[doc.id] = max(
                            title_scores.get(doc.id, 0.0),
                            distance_to_similarity(dist),
                        )
            
            return blend_title_scores(semantic_results, title_scores, title_alpha)
        except Exception as e:
            logger.warning(f"Title alpha blending failed: {e}")
            return semantic_results

    async def _apply_field_blending(
        self,
        semantic_results: list[tuple[Document, float]],
        query_embedding: list[float],
        field_alphas: dict[str, float],
        query_field_embeddings: dict[str, list[float]] | None,
        top_k: int,
        metadata_filters: dict | None,
        filters_sql: str | None,
    ) -> list[tuple[Document, float]]:
        """Apply per-field embedding blending to semantic results."""
        # Normalize alphas
        field_alphas = normalize_field_alphas(field_alphas)
        
        # Try FAISS indices path
        if hasattr(self, "field_indices") and isinstance(self.field_indices, dict):
            return self._apply_faiss_field_blending(
                semantic_results, query_embedding, field_alphas, query_field_embeddings, top_k
            )
        
        # Try PGVector field scores path
        if hasattr(self, "get_field_scores") and callable(self.get_field_scores):
            return await self._apply_pgvector_field_blending(
                semantic_results, query_embedding, field_alphas, query_field_embeddings,
                top_k, metadata_filters, filters_sql
            )
        
        return semantic_results

    def _apply_faiss_field_blending(
        self,
        semantic_results: list[tuple[Document, float]],
        query_embedding: list[float],
        field_alphas: dict[str, float],
        query_field_embeddings: dict[str, list[float]] | None,
        top_k: int,
    ) -> list[tuple[Document, float]]:
        """Apply field blending using FAISS indices."""
        try:
            import numpy as np

            for field, alpha_field in field_alphas.items():
                idx = self.field_indices.get(field)
                if not idx:
                    continue
                
                q_emb = None
                if query_field_embeddings and field in query_field_embeddings:
                    q_emb = query_field_embeddings[field]
                if q_emb is None:
                    q_emb = query_embedding
                
                q_arr = np.array([q_emb], dtype=np.float32)
                distances, faiss_ids = idx.search(q_arr, top_k * 2)
                
                field_scores = {}
                for fid, dist in zip(faiss_ids[0], distances[0], strict=False):
                    if fid != -1:
                        doc = self.doc_map.get(int(fid)) if hasattr(self, "doc_map") else None
                        if doc is not None:
                            field_scores[doc.id] = max(
                                field_scores.get(doc.id, 0.0),
                                distance_to_similarity(dist),
                            )
                
                semantic_results = blend_field_scores(semantic_results, field_scores, alpha_field)
        except Exception as e:
            logger.warning(f"FAISS field blending failed: {e}")
        
        return semantic_results

    async def _apply_pgvector_field_blending(
        self,
        semantic_results: list[tuple[Document, float]],
        query_embedding: list[float],
        field_alphas: dict[str, float],
        query_field_embeddings: dict[str, list[float]] | None,
        top_k: int,
        metadata_filters: dict | None,
        filters_sql: str | None,
    ) -> list[tuple[Document, float]]:
        """Apply field blending using PGVector field columns."""
        try:
            for field, alpha_field in field_alphas.items():
                q_emb = None
                if query_field_embeddings and field in query_field_embeddings:
                    q_emb = query_field_embeddings[field]
                if q_emb is None:
                    q_emb = query_embedding
                
                field_scores = await self.get_field_scores(
                    field, q_emb, top_k * 2, metadata_filters, filters_sql
                )
                
                semantic_results = blend_field_scores(semantic_results, field_scores, alpha_field)
        except Exception as e:
            logger.warning(f"PGVector field blending failed: {e}")
        
        return semantic_results

    # Keep _expand_context_window as a compatibility wrapper
    async def _expand_context_window(
        self, results: list[tuple[Document, float]], context_window: int
    ) -> list[tuple[Document, float]]:
        """Expand results to include surrounding chunks (compatibility wrapper)."""
        return await expand_context_window(
            results,
            context_window,
            source_doc_map=self.source_doc_map,
            chunk_fetcher=self,
        )
