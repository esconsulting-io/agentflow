"""
Result fusion strategies for combining search results from multiple sources.

This module provides different strategies for fusing results from semantic and
keyword search, including Reciprocal Rank Fusion (RRF).
"""

import logging
from abc import ABC, abstractmethod
from collections import defaultdict

from framework.knowledge.base import Document
from framework.knowledge.search_config import (
    get_fusion_config,
)

logger = logging.getLogger(__name__)


def normalize_scores_for_fusion(
    results: list[tuple[Document, float]], source_type: str
) -> list[tuple[Document, float]]:
    """
    Normalize scores to [0,1] range for proper fusion.

    Args:
        results: List of (document, score) tuples
        source_type: 'semantic' or 'keyword' to determine normalization method

    Returns:
        List of (document, score) tuples with normalized scores
    """
    if not results:
        return results

    normalized_results = []

    for doc, score in results:
        if source_type == "keyword":
            # BM25 scores are already normalized by the search function
            # but we double-check here
            normalized_score = min(max(score, 0.0), 1.0)
        elif source_type == "semantic":
            # Semantic scores from different backends may need normalization
            # Most backends already return [0,1], but we ensure it
            normalized_score = min(max(score, 0.0), 1.0)
        else:
            # Fallback normalization
            normalized_score = min(max(score, 0.0), 1.0)

        # Add normalization info to metadata for transparency
        if hasattr(doc, "metadata") and doc.metadata:
            from framework.knowledge.internals.metadata_utils import (
                enrich_metadata_efficiently,
            )

            doc.metadata = enrich_metadata_efficiently(
                doc.metadata, {}, {f"{source_type}_normalized_score": normalized_score}
            ).materialized

        normalized_results.append((doc, normalized_score))

    logger.debug(f"Normalized {len(normalized_results)} {source_type} scores to [0,1] range")
    return normalized_results


async def apply_maximal_marginal_relevance(
    results: list[tuple[Document, float]],
    query_embedding: list[float],
    lambda_param: float = 0.5,
    top_k: int = None,
) -> list[tuple[Document, float]]:
    """
    Apply Maximal Marginal Relevance (MMR) to reduce near-duplicate results.

    MMR balances relevance and diversity by selecting documents that are both
    relevant to the query and diverse compared to already selected documents.

    Args:
        results: List of (document, score) tuples
        query_embedding: Query vector for similarity calculations
        lambda_param: Balance between relevance (1.0) and diversity (0.0)
        top_k: Maximum number of results to return (None = all)

    Returns:
        MMR-selected results with updated scores
    """
    if not results or len(results) <= 1:
        return results[:top_k] if top_k else results

    try:
        import numpy as np

        from framework.knowledge.embedders.openai_embedder import OpenAIEmbedder

        # Get embedder for document similarity calculations
        embedder = OpenAIEmbedder()

        # Extract documents and prepare embeddings
        docs = [doc for doc, _ in results]
        selected_docs = []
        remaining_indices = list(range(len(results)))
        mmr_scores = []

        # Validate embedder configuration without making API calls
        try:
            # Check if OpenAI API key is available
            import os

            if not os.getenv("OPENAI_API_KEY"):
                logger.warning("OpenAI API key not found, skipping MMR diversity control")
                return results[:top_k] if top_k else results
        except Exception as e:
            logger.warning(f"Embedder configuration check failed for MMR, skipping diversity control: {e}")
            return results[:top_k] if top_k else results

        # Get embeddings for all documents (batch operation for efficiency)
        doc_embeddings = []

        for doc in docs:
            try:
                # Get document embedding (use first 1000 chars for efficiency)
                doc_emb = await embedder.embed_documents([doc.content[:10000]])
                doc_embeddings.append(doc_emb[0] if doc_emb else [0.0] * 1536)  # fallback
            except Exception as e:
                logger.warning(f"Failed to embed document {doc.id} for MMR: {e}")
                # Use zero vector as fallback
                doc_embeddings.append([0.0] * 1536)

        query_emb = np.array(query_embedding)

        # MMR selection algorithm
        while remaining_indices and (top_k is None or len(selected_docs) < top_k):
            best_score = -float("inf")
            best_idx = None

            for idx in remaining_indices:
                doc_emb = np.array(doc_embeddings[idx])

                # Relevance score (cosine similarity to query)
                relevance = np.dot(query_emb, doc_emb) / (np.linalg.norm(query_emb) * np.linalg.norm(doc_emb))

                # Diversity score (maximum similarity to already selected docs)
                if selected_docs:
                    max_similarity = max(
                        np.dot(doc_emb, np.array(doc_embeddings[selected_idx]))
                        / (np.linalg.norm(doc_emb) * np.linalg.norm(doc_embeddings[selected_idx]))
                        for selected_idx in selected_docs
                    )
                else:
                    max_similarity = 0.0

                # MMR score: balance relevance and diversity
                mmr_score = lambda_param * relevance - (1 - lambda_param) * max_similarity

                if mmr_score > best_score:
                    best_score = mmr_score
                    best_idx = idx

            if best_idx is not None:
                selected_docs.append(best_idx)
                remaining_indices.remove(best_idx)
                mmr_scores.append(best_score)
            else:
                break

        # Build final results with MMR scores
        mmr_results = []
        for i, doc_idx in enumerate(selected_docs):
            doc, original_score = results[doc_idx]
            mmr_score = mmr_scores[i]

            # Add MMR metadata for transparency
            from framework.knowledge.internals.metadata_utils import (
                enrich_metadata_efficiently,
            )

            doc.metadata = enrich_metadata_efficiently(
                doc.metadata,
                {},
                {
                    "mmr_score": float(mmr_score),
                    "mmr_lambda": lambda_param,
                    "original_score": original_score,
                    "diversity_applied": True,
                },
            ).materialized

            mmr_results.append((doc, mmr_score))

        logger.debug(f"MMR selected {len(mmr_results)} diverse results from {len(results)} candidates")
        return mmr_results

    except ImportError:
        logger.warning("MMR dependencies not available, skipping diversity control")
        return results[:top_k] if top_k else results
    except Exception as e:
        logger.warning(f"MMR processing failed: {e}, returning original results")
        return results[:top_k] if top_k else results


class ResultFusionStrategy(ABC):
    """Abstract base class for result fusion strategies."""

    @abstractmethod
    def fuse(
        self,
        semantic_results: list[tuple[Document, float]],
        keyword_results: list[tuple[Document, float]],
        **kwargs,
    ) -> list[tuple[Document, float]]:
        """
        Fuse semantic and keyword search results.

        Args:
            semantic_results: List of (document, score) tuples from semantic search
            keyword_results: List of (document, score) tuples from keyword search
            **kwargs: Additional fusion parameters

        Returns:
            Fused list of (document, score) tuples
        """
        pass


class ReciprocalRankFusion(ResultFusionStrategy):
    """
    Reciprocal Rank Fusion (RRF) implementation.

    RRF is a popular method for combining ranked lists that doesn't require
    score normalization and is robust across different scoring systems.

    Formula: RRF_score = sum(1 / (k + rank_i)) for each list where item appears
    """

    def __init__(self, k: int = None, semantic_weight: float = None, keyword_weight: float = None):
        """
        Initialize RRF fusion strategy.

        Args:
            k: RRF parameter - controls fusion aggressiveness (defaults to standard value)
            semantic_weight: Weight for semantic search results
            keyword_weight: Weight for keyword search results
        """
        fusion_config = get_fusion_config("reciprocal_rank_fusion")
        self.k = k or fusion_config.k_parameter
        self.semantic_weight = semantic_weight or fusion_config.semantic_weight
        self.keyword_weight = keyword_weight or fusion_config.keyword_weight

    def fuse(
        self,
        semantic_results: list[tuple[Document, float]],
        keyword_results: list[tuple[Document, float]],
        **kwargs,
    ) -> list[tuple[Document, float]]:
        """
        Apply Reciprocal Rank Fusion to combine results.

        Args:
            semantic_results: Semantic search results
            keyword_results: Keyword search results

        Returns:
            Fused results sorted by RRF score
        """
        # Create mapping from document ID to document and track all unique docs
        doc_map: dict[str, Document] = {}
        rrf_scores: dict[str, float] = defaultdict(float)
        source_info: dict[str, list[str]] = defaultdict(list)

        # Runtime overrides with adaptive k based on top_k
        # If user explicitly provides rrf_k, use it; otherwise make k adaptive
        explicit_k = kwargs.get("rrf_k")
        
        if explicit_k is not None:
            # User explicitly set k - respect their choice
            try:
                local_k = int(explicit_k)
                if local_k <= 0:
                    local_k = 60  # Invalid value, use default
            except Exception:
                local_k = 60
        else:
            # Make k adaptive based on result set size for better discrimination
            # Formula: k = max(top_k, min(2 * top_k, 60))
            # This gives good spread for small top_k, caps at 60 for large top_k
            max_results = max(len(semantic_results), len(keyword_results))
            if max_results > 0:
                local_k = max(max_results, min(2 * max_results, 60))
            else:
                local_k = self.k or 60
        alpha = kwargs.get("alpha")
        if alpha is not None:
            try:
                alpha = float(alpha)
                if 0.0 <= alpha <= 1.0:
                    semantic_w = alpha
                    keyword_w = 1.0 - alpha
                else:
                    semantic_w = self.semantic_weight
                    keyword_w = self.keyword_weight
            except Exception:
                semantic_w = self.semantic_weight
                keyword_w = self.keyword_weight
        else:
            semantic_w = self.semantic_weight
            keyword_w = self.keyword_weight

        # Normalize scores before fusion for proper RRF behavior
        # RRF works best when ranks are meaningful, but normalization ensures consistency
        semantic_results = normalize_scores_for_fusion(semantic_results, "semantic")
        keyword_results = normalize_scores_for_fusion(keyword_results, "keyword")

        # Track metadata from both sources for merging
        semantic_metadata: dict[str, dict[str, Any]] = {}
        keyword_metadata: dict[str, dict[str, Any]] = {}
        
        # Process semantic results (RRF uses ranks, not raw scores)
        for rank, (doc, _score) in enumerate(semantic_results, 1):
            doc_id = self._get_doc_id(doc)
            if doc_id not in doc_map:
                doc_map[doc_id] = doc
            # Store semantic metadata for later merging
            semantic_metadata[doc_id] = {k: v for k, v in doc.metadata.items() if 'semantic' in k.lower()}
            rrf_scores[doc_id] += semantic_w * (1.0 / (local_k + rank))
            source_info[doc_id].append("semantic")

        # Process keyword results (RRF uses ranks, not raw scores)
        for rank, (doc, _score) in enumerate(keyword_results, 1):
            doc_id = self._get_doc_id(doc)
            if doc_id not in doc_map:
                doc_map[doc_id] = doc
            # Store keyword metadata for later merging
            keyword_metadata[doc_id] = {k: v for k, v in doc.metadata.items() if 'bm25' in k.lower() or 'keyword' in k.lower()}
            rrf_scores[doc_id] += keyword_w * (1.0 / (local_k + rank))
            source_info[doc_id].append("keyword")

        # Create final results with enhanced metadata
        fused_results = []
        for doc_id, rrf_score in rrf_scores.items():
            doc = doc_map[doc_id]

            # Enhance document metadata with fusion information using efficient lazy copying
            from framework.knowledge.internals.metadata_utils import (
                enrich_metadata_efficiently,
            )

            # Merge metadata from both sources (preserve both semantic_score and bm25_score)
            merged_metadata = {
                **semantic_metadata.get(doc_id, {}),
                **keyword_metadata.get(doc_id, {}),
                "rrf_score": rrf_score,
                "fusion_sources": source_info[doc_id],
                "found_in_both": len(source_info[doc_id]) > 1,
            }
            
            # Set source based on which searches returned this document
            sources = source_info[doc_id]
            if len(sources) > 1:
                # Document was returned by BOTH semantic and keyword search
                merged_metadata["source"] = "both"
            elif "semantic" in sources:
                # Document was ONLY returned by semantic search
                merged_metadata["source"] = "semantic"
            elif "keyword" in sources:
                # Document was ONLY returned by keyword search
                merged_metadata["source"] = "keyword"

            doc.metadata = enrich_metadata_efficiently(
                doc.metadata,
                {},
                merged_metadata,
            ).materialized

            fused_results.append((doc, rrf_score))

        # Sort by RRF score (descending)
        fused_results.sort(key=lambda x: x[1], reverse=True)

        logger.debug(
            f"RRF fusion: {len(semantic_results)} semantic + {len(keyword_results)} keyword → {len(fused_results)} fused results"
        )

        return fused_results

    def _get_doc_id(self, doc: Document) -> str:
        """Extract document ID for deduplication."""
        if hasattr(doc, "id"):
            return doc.id
        elif hasattr(doc, "metadata") and "id" in doc.metadata:
            return doc.metadata["id"]
        else:
            # Fallback: use content hash
            return str(hash(doc.content))


class WeightedScoreFusion(ResultFusionStrategy):
    """
    Simple weighted score fusion strategy.

    Combines results by normalizing scores and applying weights.
    """

    def __init__(self, semantic_weight: float = None, keyword_weight: float = None):
        """
        Initialize weighted fusion strategy.

        Args:
            semantic_weight: Weight for semantic scores (defaults to standard value)
            keyword_weight: Weight for keyword scores (defaults to standard value)
        """
        fusion_config = get_fusion_config("weighted_fusion")
        self.semantic_weight = semantic_weight or fusion_config.semantic_weight
        self.keyword_weight = keyword_weight or fusion_config.keyword_weight

    def fuse(
        self,
        semantic_results: list[tuple[Document, float]],
        keyword_results: list[tuple[Document, float]],
        **kwargs,
    ) -> list[tuple[Document, float]]:
        """
        Apply weighted score fusion.

        Args:
            semantic_results: Semantic search results
            keyword_results: Keyword search results

        Returns:
            Fused results sorted by weighted score
        """
        # Ensure proper normalization before weighted fusion
        semantic_results = normalize_scores_for_fusion(semantic_results, "semantic")
        keyword_results = normalize_scores_for_fusion(keyword_results, "keyword")

        # Extract normalized scores
        semantic_scores = [score for _, score in semantic_results]
        keyword_scores = [score for _, score in keyword_results]

        # Create document maps
        semantic_doc_map = {
            self._get_doc_id(doc): (doc, norm_score)
            for (doc, _), norm_score in zip(semantic_results, semantic_scores, strict=False)
        }
        keyword_doc_map = {
            self._get_doc_id(doc): (doc, norm_score)
            for (doc, _), norm_score in zip(keyword_results, keyword_scores, strict=False)
        }

        # Combine scores
        all_doc_ids = set(semantic_doc_map.keys()) | set(keyword_doc_map.keys())
        fused_results = []

        for doc_id in all_doc_ids:
            semantic_score = semantic_doc_map.get(doc_id, (None, 0.0))[1]
            keyword_score = keyword_doc_map.get(doc_id, (None, 0.0))[1]

            # Get document (prefer semantic if available)
            doc = (semantic_doc_map.get(doc_id) or keyword_doc_map.get(doc_id))[0]

            # Calculate weighted score
            final_score = self.semantic_weight * semantic_score + self.keyword_weight * keyword_score

            # Enhance metadata using efficient lazy copying
            from framework.knowledge.internals.metadata_utils import (
                enrich_metadata_efficiently,
            )

            doc.metadata = enrich_metadata_efficiently(
                doc.metadata,
                {},
                {
                    "semantic_score": semantic_score,
                    "keyword_score": keyword_score,
                    "weighted_score": final_score,
                },
            ).materialized

            fused_results.append((doc, final_score))

        # Sort by final score
        fused_results.sort(key=lambda x: x[1], reverse=True)

        return fused_results

    def _clamp_scores(self, scores: list[float]) -> list[float]:
        """Clamp scores to 0..1, assuming upstream normalization already applied."""
        clamped: list[float] = []
        for s in scores:
            try:
                v = float(s)
            except Exception:
                v = 0.0
            if v < 0.0:
                v = 0.0
            elif v > 1.0:
                v = 1.0
            clamped.append(v)
        return clamped

    def _get_doc_id(self, doc: Document) -> str:
        """Extract document ID for deduplication."""
        if hasattr(doc, "id"):
            return doc.id
        elif hasattr(doc, "metadata") and "id" in doc.metadata:
            return doc.metadata["id"]
        else:
            return str(hash(doc.content))


class BordaCountFusion(ResultFusionStrategy):
    """
    Borda Count fusion strategy.

    Assigns points based on rank position and sums across result lists.
    """

    def fuse(
        self,
        semantic_results: list[tuple[Document, float]],
        keyword_results: list[tuple[Document, float]],
        **kwargs,
    ) -> list[tuple[Document, float]]:
        """
        Apply Borda Count fusion.

        Args:
            semantic_results: Semantic search results
            keyword_results: Keyword search results

        Returns:
            Fused results sorted by Borda score
        """
        doc_map: dict[str, Document] = {}
        borda_scores: dict[str, float] = defaultdict(float)

        # Assign Borda points for semantic results
        for rank, (doc, _score) in enumerate(semantic_results):
            doc_id = self._get_doc_id(doc)
            doc_map[doc_id] = doc
            points = len(semantic_results) - rank
            borda_scores[doc_id] += points

        # Assign Borda points for keyword results
        for rank, (doc, _score) in enumerate(keyword_results):
            doc_id = self._get_doc_id(doc)
            doc_map[doc_id] = doc
            points = len(keyword_results) - rank
            borda_scores[doc_id] += points

        # Create final results
        fused_results = []
        for doc_id, borda_score in borda_scores.items():
            doc = doc_map[doc_id]

            # Enhance metadata using efficient lazy copying
            from framework.knowledge.internals.metadata_utils import (
                enrich_metadata_efficiently,
            )

            doc.metadata = enrich_metadata_efficiently(doc.metadata, {}, {"borda_score": borda_score}).materialized

            fused_results.append((doc, borda_score))

        # Sort by Borda score
        fused_results.sort(key=lambda x: x[1], reverse=True)

        return fused_results

    def _get_doc_id(self, doc: Document) -> str:
        """Extract document ID for deduplication."""
        if hasattr(doc, "id"):
            return doc.id
        elif hasattr(doc, "metadata") and "id" in doc.metadata:
            return doc.metadata["id"]
        else:
            return str(hash(doc.content))


class FusionStrategyFactory:
    """Factory for creating fusion strategies."""

    @staticmethod
    def create_strategy(strategy_name: str = "rrf", **kwargs) -> ResultFusionStrategy:
        """
        Create fusion strategy by name.

        Args:
            strategy_name: Name of strategy ("rrf", "weighted", "borda")
            **kwargs: Strategy-specific parameters

        Returns:
            Fusion strategy instance
        """
        if strategy_name == "rrf":
            return ReciprocalRankFusion(**kwargs)
        elif strategy_name == "weighted":
            return WeightedScoreFusion(**kwargs)
        elif strategy_name == "borda":
            return BordaCountFusion(**kwargs)
        else:
            raise ValueError(f"Unknown fusion strategy: {strategy_name}")
