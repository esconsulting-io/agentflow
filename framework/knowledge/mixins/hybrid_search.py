"""
Hybrid search mixin providing shared BM25 and hybrid search functionality.

This mixin can be used by any vector database implementation to provide
consistent hybrid search behavior combining semantic and keyword search.
"""

import logging
from abc import abstractmethod
from typing import Any, Literal

from framework.knowledge.internals.metadata_utils import enrich_metadata_efficiently

try:
    from rank_bm25 import BM25Okapi

    BM25_AVAILABLE = True
except ImportError:
    BM25_AVAILABLE = False
    BM25Okapi = None

from framework.knowledge.base import Document
from framework.knowledge.search_config import get_context_score, normalize_bm25_score

from .metadata_filtering import MetadataFilterMixin
from .result_fusion import FusionStrategyFactory
from .tokenizer import TokenizerFactory

logger = logging.getLogger(__name__)


class HybridSearchMixin(MetadataFilterMixin):
    """
    Mixin providing shared hybrid search functionality for vector databases.

    This mixin handles:
    - BM25 indexing and keyword search
    - Result fusion strategies
    - Context window expansion
    - Consistent search behavior across implementations

    Vector database implementations should inherit from this mixin and implement
    the abstract methods for semantic search.
    """

    def __init__(self, content_type: str = "general", fusion_strategy: str = "rrf"):
        """
        Initialize hybrid search mixin.

        Args:
            content_type: Type of content for appropriate tokenization
            fusion_strategy: Strategy for fusing semantic and keyword results
        """
        super().__init__()

        # BM25 components
        self.bm25_index: BM25Okapi | None = None
        self.bm25_corpus: list[list[str]] = []
        self.tokenizer = TokenizerFactory.create_tokenizer(content_type)

        # Document tracking for BM25
        self.doc_content_map: dict[str, str] = {}  # doc_id -> content
        self.corpus_to_doc_map: list[str] = []  # corpus_index -> doc_id

        # Result fusion
        self.fusion_strategy = FusionStrategyFactory.create_strategy(fusion_strategy)

        # Source document mapping for context expansion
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
        """
        Perform semantic search using vector similarity.

        This method must be implemented by the specific vector database.

        Args:
            query_embedding: Query vector embedding
            top_k: Number of results to return
            threshold: Minimum similarity threshold
            metadata_filters: Optional metadata filters

        Returns:
            List of (document, score) tuples from semantic search
        """
        pass

    def add_documents_to_bm25(self, documents: list[Document]):
        """
        Add documents to BM25 index.

        Args:
            documents: Documents to add to BM25 index
        """
        if not BM25_AVAILABLE:
            logger.warning("BM25 not available - install rank_bm25 package")
            return

        new_tokenized_docs = []

        for doc in documents:
            # Store document content mapping
            self.doc_content_map[doc.id] = doc.content

            # Tokenize and add to corpus
            tokenized_content = self.tokenizer.tokenize(doc.content)
            new_tokenized_docs.append(tokenized_content)
            self.corpus_to_doc_map.append(doc.id)

            # Update source document mapping for context expansion
            source_file = doc.metadata.get("source_file")
            if source_file:
                if source_file not in self.source_doc_map:
                    self.source_doc_map[source_file] = []
                self.source_doc_map[source_file].append(doc)

        # Update BM25 index
        if self.bm25_index is None:
            # First time: build initial index
            self.bm25_corpus = new_tokenized_docs
            self.bm25_index = BM25Okapi(self.bm25_corpus)
        else:
            # Incremental update: extend corpus and rebuild index
            self.bm25_corpus.extend(new_tokenized_docs)
            self.bm25_index = BM25Okapi(self.bm25_corpus)

        # Sort source documents by chunk number for context expansion
        for source_file in self.source_doc_map:
            self.source_doc_map[source_file].sort(
                key=lambda d: d.metadata.get("chunk_number", 0)
            )

    async def _keyword_search(
        self, query: str, top_k: int, metadata_filters: dict | None = None
    ) -> list[tuple[Document, float]]:
        """
        Perform keyword search using BM25.

        Args:
            query: Search query string
            top_k: Number of results to return
            metadata_filters: Optional metadata filters

        Returns:
            List of (document, score) tuples from keyword search
        """
        if not self.bm25_index or not query:
            return []

        try:
            # Tokenize query
            tokenized_query = self.tokenizer.tokenize(query)
            if not tokenized_query:
                return []

            # Get BM25 scores
            bm25_scores = self.bm25_index.get_scores(tokenized_query)

            # Create candidate results with document IDs
            candidates = [
                (self.corpus_to_doc_map[i], score)
                for i, score in enumerate(bm25_scores)
                if i < len(self.corpus_to_doc_map)
            ]

            # Sort by score and take top results
            candidates.sort(key=lambda x: x[1], reverse=True)
            candidates = candidates[:top_k]

            # Convert to document objects and apply metadata filtering
            results = []
            for doc_id, score in candidates:
                if doc_id in self.doc_content_map:
                    # Create document object (implementation-specific)
                    doc = await self._create_document_from_id(doc_id)

                    # Apply metadata filtering
                    if not metadata_filters or self.matches_metadata_filters(
                        doc.metadata, metadata_filters
                    ):
                        # Normalize BM25 score to 0-1 range using centralized function
                        normalized_score = normalize_bm25_score(score)

                        # Add keyword search metadata using efficient lazy copying
                        doc.metadata = enrich_metadata_efficiently(
                            doc.metadata,
                            {},
                            {
                                "source": "keyword",
                                "search_source": "keyword",
                                "bm25_score": score,
                                "bm25_normalized_score": normalized_score,
                            },
                        ).materialized

                        results.append((doc, normalized_score))

            logger.debug(f"BM25 keyword search returned {len(results)} results")
            return results

        except Exception as e:
            logger.warning(f"BM25 search failed: {e}")
            return []

    @abstractmethod
    async def _create_document_from_id(self, doc_id: str) -> Document:
        """
        Create a Document object from document ID.

        This method must be implemented by the specific vector database
        to retrieve the full document with metadata.

        Args:
            doc_id: Document identifier

        Returns:
            Document object
        """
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

        Returns:
            List of (document, score) tuples
        """
        if search_type == "semantic":
            results = await self._semantic_search(
                query_embedding,
                top_k * 2,
                threshold,
                metadata_filters,
                filters_sql=filters_sql,
            )
        elif search_type == "keyword":
            results = await self._keyword_search(query, top_k * 2, metadata_filters)
        else:  # hybrid
            # Run both searches in parallel
            import asyncio

            semantic_task = self._semantic_search(
                query_embedding,
                top_k * 2,
                threshold,
                metadata_filters,
                filters_sql=filters_sql,
            )
            keyword_task = self._keyword_search(query, top_k * 2, metadata_filters)

            semantic_results, keyword_results = await asyncio.gather(
                semantic_task, keyword_task
            )

            # Optional secondary field fusion: title embeddings
            # If backend has a title index and alpha_title specified via kwargs, we can blend
            if (
                title_alpha is not None
                and hasattr(self, "title_index")
                and self.title_index is not None
            ):
                try:
                    import numpy as np

                    query_title_emb = query_title_embedding
                    if query_title_emb is None:
                        # Derive title embedding via same query embedding if not provided
                        query_title_emb = query_embedding
                    q_arr = np.array([query_title_emb], dtype=np.float32)
                    distances, faiss_ids = self.title_index.search(q_arr, top_k * 2)
                    # Map faiss ids to documents
                    title_scores = {}
                    from framework.knowledge.search_config import distance_to_similarity

                    for fid, dist in zip(faiss_ids[0], distances[0], strict=False):
                        if fid != -1:
                            doc = (
                                self.doc_map.get(int(fid))
                                if hasattr(self, "doc_map")
                                else None
                            )
                            if doc is not None:
                                title_scores[doc.id] = max(
                                    title_scores.get(doc.id, 0.0),
                                    distance_to_similarity(dist),
                                )
                    # Blend title scores into semantic results
                    blended = []
                    ta = float(title_alpha)
                    for doc, s in semantic_results:
                        ts = title_scores.get(doc.id, 0.0)
                        blended.append((doc, (1.0 - ta) * s + ta * ts))
                    semantic_results = blended
                except Exception as e:
                    # Log title alpha blending failure but continue with original scores
                    from framework.knowledge.internals.error_handling import (
                        ErrorCategory,
                        ErrorSeverity,
                        handle_error_gracefully,
                    )

                    await handle_error_gracefully(
                        error=e,
                        operation="title_alpha_blending",
                        category=ErrorCategory.INTERNAL,
                        severity=ErrorSeverity.LOW,
                        context={
                            "title_alpha": ta,
                            "has_title_scores": bool(title_scores),
                        },
                        fallback_value=None,
                    )

            # Generic per-field FAISS indices blending
            if field_alphas:
                # Guardrail: normalize alphas so total contribution <= 1 when combined with title_alpha
                try:
                    local_field_alphas = dict(field_alphas or {})
                    ta = float(title_alpha) if title_alpha is not None else 0.0
                    total = sum(float(v) for v in local_field_alphas.values()) + max(
                        0.0, ta
                    )
                    if total > 1.0 and total > 0.0:
                        scale = (1.0 - max(0.0, ta)) / max(1e-6, (total - max(0.0, ta)))
                        logger.debug(
                            f"Normalizing field alphas: total={total:.3f}, scale={scale:.3f}"
                        )
                        for k in list(local_field_alphas.keys()):
                            try:
                                local_field_alphas[k] = max(
                                    0.0, float(local_field_alphas[k]) * scale
                                )
                            except Exception:
                                local_field_alphas[k] = 0.0
                    field_alphas = local_field_alphas
                except Exception:
                    pass
                # FAISS per-field indices path
                if hasattr(self, "field_indices") and isinstance(
                    self.field_indices, dict
                ):
                    try:
                        import numpy as np

                        from framework.knowledge.search_config import (
                            distance_to_similarity,
                        )

                        for field, alpha_field in field_alphas.items():
                            idx = self.field_indices.get(field)
                            if not idx:
                                continue
                            q_emb = None
                            if (
                                query_field_embeddings
                                and field in query_field_embeddings
                            ):
                                q_emb = query_field_embeddings[field]
                            if q_emb is None:
                                q_emb = query_embedding
                            q_arr = np.array([q_emb], dtype=np.float32)
                            distances, faiss_ids = idx.search(q_arr, top_k * 2)
                            field_scores = {}
                            for fid, dist in zip(
                                faiss_ids[0], distances[0], strict=False
                            ):
                                if fid != -1:
                                    doc = (
                                        self.doc_map.get(int(fid))
                                        if hasattr(self, "doc_map")
                                        else None
                                    )
                                    if doc is not None:
                                        field_scores[doc.id] = max(
                                            field_scores.get(doc.id, 0.0),
                                            distance_to_similarity(dist),
                                        )
                            # Apply blending for this field with normalization guard
                            af = max(0.0, min(1.0, float(alpha_field)))
                            for i, (doc, s) in enumerate(semantic_results):
                                fs = field_scores.get(doc.id, 0.0)
                                semantic_results[i] = (doc, (1.0 - af) * s + af * fs)
                    except Exception:
                        pass
                # PGVector per-field columns path via helper method
                elif hasattr(self, "get_field_scores") and callable(
                    self.get_field_scores
                ):
                    try:
                        # For each field, fetch scores from DB and blend
                        for field, alpha_field in field_alphas.items():
                            q_emb = None
                            if (
                                query_field_embeddings
                                and field in query_field_embeddings
                            ):
                                q_emb = query_field_embeddings[field]
                            if q_emb is None:
                                q_emb = query_embedding
                            # get_field_scores returns dict id->similarity
                            field_scores = await self.get_field_scores(
                                field, q_emb, top_k * 2, metadata_filters, filters_sql
                            )
                            af = max(0.0, min(1.0, float(alpha_field)))
                            for i, (doc, s) in enumerate(semantic_results):
                                fs = field_scores.get(doc.id, 0.0)
                                semantic_results[i] = (doc, (1.0 - af) * s + af * fs)
                    except Exception:
                        pass

            # Fuse results with runtime knobs
            results = self.fusion_strategy.fuse(
                semantic_results, keyword_results, alpha=alpha, rrf_k=rrf_k
            )
            # Ensure metadata reflects source contributions
            try:
                enriched = []
                sem_ids = (
                    {self._get_doc_id(d) for d, _ in semantic_results}
                    if hasattr(self, "_get_doc_id")
                    else {getattr(d, "id", None) for d, _ in semantic_results}
                )
                kw_ids = (
                    {self._get_doc_id(d) for d, _ in keyword_results}
                    if hasattr(self, "_get_doc_id")
                    else {getattr(d, "id", None) for d, _ in keyword_results}
                )
                for doc, score in results:
                    srcs = []
                    did = getattr(doc, "id", None)
                    if did in sem_ids:
                        srcs.append("semantic")
                    if did in kw_ids:
                        srcs.append("keyword")
                    md = getattr(doc, "metadata", {}) or {}
                    if hasattr(doc, "metadata"):
                        md_copy = (
                            md.model_copy() if hasattr(md, "model_copy") else dict(md)
                        )
                    else:
                        md_copy = {}
                    source_val = (
                        "both"
                        if len(srcs) > 1
                        else (
                            srcs[0]
                            if srcs
                            else (md.get("source") if hasattr(md, "get") else "unknown")
                        )
                    )
                    if hasattr(md_copy, "custom"):
                        custom = dict(getattr(md_copy, "custom", {}) or {})
                        custom.update({"source": source_val})
                        md_copy.custom = custom
                    else:
                        md_copy.update({"source": source_val})
                    doc.metadata = md_copy
                    enriched.append((doc, score))
                results = enriched
            except Exception:
                pass

        # Apply context window expansion if requested
        if context_window > 0:
            results = await self._expand_context_window(results, context_window)

        # Optional freshness/time-decay boosting
        if freshness_boost:
            import math
            from datetime import datetime, timezone

            now = datetime.now(timezone.utc)
            half_life = freshness_half_life_days or 30.0
            decay_lambda = math.log(2) / max(half_life, 1e-6)
            boosted = []
            for doc, score in results:
                md = getattr(doc, "metadata", {}) or {}
                date_str = md.get("modified_date") or md.get("created_date")
                if date_str:
                    try:
                        # Parse ISO date
                        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                        age_days = max((now - dt).total_seconds() / 86400.0, 0.0)
                        freshness = math.exp(-decay_lambda * age_days)
                        score *= 0.5 + 0.5 * freshness  # clamp to [0.5,1]
                    except Exception:
                        pass
                boosted.append((doc, score))
            results = boosted

        # Sort and limit results
        results.sort(key=lambda x: x[1], reverse=True)
        return results[:top_k]

    async def _expand_context_window(
        self, results: list[tuple[Document, float]], context_window: int
    ) -> list[tuple[Document, float]]:
        """
        Expand results to include surrounding chunks from the same source.

        Args:
            results: Original search results
            context_window: Number of surrounding chunks to include

        Returns:
            Expanded results including context
        """
        expanded_docs = set()
        expanded_results = []

        for doc, score in results:
            source_file = doc.metadata.get("source_file")
            if source_file and source_file in self.source_doc_map:
                source_chunks = self.source_doc_map[source_file]

                # Find the primary document in source chunks
                primary_index = next(
                    (
                        i
                        for i, source_doc in enumerate(source_chunks)
                        if source_doc.id == doc.id
                    ),
                    -1,
                )

                if primary_index != -1:
                    # Include surrounding chunks
                    start = max(0, primary_index - context_window)
                    end = min(len(source_chunks), primary_index + context_window + 1)

                    for i in range(start, end):
                        chunk = source_chunks[i]
                        if chunk.id not in expanded_docs:
                            # Use original score for primary chunk, calculate context score for others
                            if i == primary_index:
                                chunk_score = score
                            else:
                                distance_from_match = abs(i - primary_index)
                                chunk_score = get_context_score(
                                    score, distance_from_match
                                )

                            # Mark context chunks in metadata using efficient lazy copying
                            from framework.knowledge.internals.metadata_utils import (
                                enrich_metadata_efficiently,
                            )

                            chunk_metadata = enrich_metadata_efficiently(
                                chunk.metadata,
                                {},
                                {
                                    "is_context_chunk": (i != primary_index),
                                    "context_distance": abs(i - primary_index),
                                },
                            ).materialized

                            context_doc = Document(
                                id=chunk.id,
                                content=chunk.content,
                                metadata=chunk_metadata,
                            )

                            expanded_results.append((context_doc, chunk_score))
                            expanded_docs.add(chunk.id)
            else:
                # No context available, include original document
                if doc.id not in expanded_docs:
                    expanded_results.append((doc, score))
                    expanded_docs.add(doc.id)

        return expanded_results

    def get_bm25_stats(self) -> dict[str, Any]:
        """
        Get BM25 index statistics.

        Returns:
            Dictionary with BM25 statistics
        """
        return {
            "total_documents": len(self.doc_content_map),
            "corpus_size": len(self.bm25_corpus),
            "bm25_available": BM25_AVAILABLE,
            "bm25_initialized": self.bm25_index is not None,
            "tokenizer_type": type(self.tokenizer).__name__,
            "source_files": len(self.source_doc_map),
        }
