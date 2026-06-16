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

_THRESHOLD_CANDIDATE_MULTIPLIER = 4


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
        metadata_filters: dict | None = None,
        filters_sql: str | None = None,
        title_alpha: float | None = None,
        field_alphas: dict[str, float] | None = None,
        query_title_embedding: list[float] | None = None,
        query_field_embeddings: dict[str, list[float]] | None = None,
    ) -> list[tuple[Document, float]]:
        """Return up to ``top_k`` candidates by blended similarity (no threshold applied)."""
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

        Score contract: relevance and freshness are separate axes.
        ``threshold`` gates the *undecayed* semantic relevance score (blended
        cosine for semantic, per-field weights folded into the single
        index-eligible SQL pass) — freshness decay (always ≤ 1) is a
        ranking-only signal and must never pull an aged-but-relevant doc under
        the relevance gate. The gate runs BEFORE freshness decay and BEFORE RRF
        fusion, so a high semantic threshold never discards a strong
        keyword-only hit (the post-RRF score is on a different scale).

        The returned score depends on ``search_type``:

        - ``semantic`` / ``keyword``: the freshness-decayed relevance score
          (decay folded into the value used for ordering).
        - ``hybrid``: the RRF-fused score (sum of ``1 / (k + rank)``).
          Freshness decay shapes only the pre-fusion per-source ranking input;
          it is NOT carried in the returned fused score. Scores are therefore
          not comparable across ``search_type`` values.

        Args:
            query_embedding: Query vector embedding
            query: Query string
            top_k: Number of results to return
            threshold: Minimum relevance for the semantic score (cosine scale)
            search_type: Type of search to perform
            context_window: Number of surrounding chunks to include. ``top_k``
                bounds the *seed* chunks selected before expansion; when this is
                > 0 the returned list can exceed ``top_k`` because each seed's
                neighbors are appended (the final list is not re-truncated).
            metadata_filters: Optional metadata filters
            alpha: Hybrid balance (0=keyword, 1=semantic)
            rrf_k: RRF k parameter
            freshness_boost: Enable freshness boosting
            freshness_half_life_days: Half-life for freshness decay
            title_alpha: Weight for title embeddings (handled by PGVector in SQL)
            query_title_embedding: Embedding for title search (handled by PGVector in SQL)
            field_alphas: Weights for field embeddings (handled by PGVector in SQL)
            query_field_embeddings: Embeddings for field search (handled by PGVector in SQL)

        Returns:
            List of (document, score) tuples
        """
        half_life = freshness_half_life_days or 30.0
        semantic_top_k = top_k * _THRESHOLD_CANDIDATE_MULTIPLIER if threshold > 0.0 else top_k

        if search_type == "semantic":
            results = await self._semantic_search(
                query_embedding,
                semantic_top_k,
                metadata_filters,
                filters_sql=filters_sql,
                title_alpha=title_alpha,
                field_alphas=field_alphas,
                query_title_embedding=query_title_embedding,
                query_field_embeddings=query_field_embeddings,
            )
            # Gate on the undecayed relevance score, then apply freshness for
            # ranking only — decay must not push an aged-but-relevant doc
            # under the relevance threshold.
            if threshold > 0.0:
                results = [(d, s) for d, s in results if float(s or 0.0) >= threshold]
            if freshness_boost:
                results = apply_freshness_boost(results, half_life)
        elif search_type == "keyword":
            results = await self._keyword_search(query, top_k, metadata_filters, filters_sql=filters_sql)
            if freshness_boost:
                results = apply_freshness_boost(results, half_life)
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
                freshness_boost=bool(freshness_boost),
                freshness_half_life_days=half_life,
                title_alpha=title_alpha,
                query_title_embedding=query_title_embedding,
                field_alphas=field_alphas,
                query_field_embeddings=query_field_embeddings,
            )

        # Deterministic sort + limit. The threshold was already applied on the
        # undecayed cosine-scale semantic score (above for semantic-only,
        # inside _execute_hybrid_search before freshness/RRF for hybrid); it is
        # deliberately NOT reapplied here because the post-RRF fused score is on
        # a different scale and keyword-only hits must survive a high semantic
        # threshold. Freshness decay only reorders within the surviving set.
        results.sort(key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))))
        # ``top_k`` selects the seed chunks for optional context expansion.
        # When context_window > 0, neighbors can expand the final list beyond
        # top_k so callers receive the requested surrounding context.
        results = results[:top_k]

        # Apply context window expansion
        if context_window > 0:
            results = await expand_context_window(
                results,
                context_window,
                chunk_fetcher=self,  # self implements the ChunkFetcher protocol
            )
            results = enrich_context_source_metadata(results)
            results.sort(key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))))

        return results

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
        freshness_boost: bool,
        freshness_half_life_days: float,
        title_alpha: float | None,
        query_title_embedding: list[float] | None,
        field_alphas: dict[str, float] | None,
        query_field_embeddings: dict[str, list[float]] | None,
    ) -> list[tuple[Document, float]]:
        """
        Execute hybrid search with both semantic and keyword.

        Per-field embedding blending is folded into the single index-eligible
        semantic candidate pass (no extra full-scan field queries). Per-branch
        adjustments are finalized BEFORE RRF fusion. The threshold gates the
        true (undecayed) semantic relevance score: blended cosine → threshold
        (semantic branch only) → optional freshness decay for ranking. RRF then
        fuses the surviving candidates. Keyword-only hits are intentionally not
        threshold-filtered — a high semantic threshold must not drop a strong
        lexical match — and freshness decay never gates relevance.
        """
        # Run both searches in parallel
        semantic_task = self._semantic_search(
            query_embedding,
            top_k * _THRESHOLD_CANDIDATE_MULTIPLIER if threshold > 0.0 else top_k,
            metadata_filters,
            filters_sql=filters_sql,
            title_alpha=title_alpha,
            field_alphas=field_alphas,
            query_title_embedding=query_title_embedding,
            query_field_embeddings=query_field_embeddings,
        )
        keyword_task = self._keyword_search(query, top_k, metadata_filters, filters_sql=filters_sql)
        semantic_results, keyword_results = await asyncio.gather(semantic_task, keyword_task)

        # Gate the semantic branch on the undecayed relevance score before any
        # freshness decay — decay (always ≤ 1) is ranking-only and must not
        # drop an aged-but-relevant doc under the relevance threshold.
        if threshold > 0.0:
            semantic_results = [(d, s) for d, s in semantic_results if float(s or 0.0) >= threshold]

        if freshness_boost:
            semantic_results = apply_freshness_boost(semantic_results, freshness_half_life_days)
            keyword_results = apply_freshness_boost(keyword_results, freshness_half_life_days)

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
