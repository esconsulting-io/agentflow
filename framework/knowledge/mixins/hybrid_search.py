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
from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin
from framework.knowledge.mixins.result_fusion import FusionStrategyFactory
from framework.knowledge.mixins.tokenizer import TokenizerFactory
from framework.knowledge.search_config import get_context_score, normalize_bm25_score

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
            # Store FULL document (not just content) for context expansion
            # This avoids DB roundtrips during search while preserving metadata
            self.doc_content_map[doc.id] = doc  # Changed: store Document object, not just content

            # Tokenize and add to corpus
            tokenized_content = self.tokenizer.tokenize(doc.content)
            new_tokenized_docs.append(tokenized_content)
            self.corpus_to_doc_map.append(doc.id)

            # Update source document mapping for context expansion
            # Skip synthetic overview chunks so neighbor expansion uses only real chunk neighbors
            if not doc.metadata.get("is_overview"):
                source_file = doc.metadata.get("source_file")
                if source_file:
                    if source_file not in self.source_doc_map:
                        self.source_doc_map[source_file] = []
                    self.source_doc_map[source_file].append(doc)
                    logger.info(f"[BM25] Added doc {doc.id[:50]} to source_doc_map[{source_file}] (map now has {len(self.source_doc_map[source_file])} docs for this file)")
                else:
                    logger.warning(f"[BM25] Document {doc.id[:50]} missing source_file - context expansion won't work")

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
                key=lambda d: d.metadata.get("chunk_index", d.metadata.get("chunk_number", 0))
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
                # Retrieve full document from cache (now stores Document objects, not just content)
                if doc_id in self.doc_content_map:
                    doc = self.doc_content_map[doc_id]  # Get full Document with metadata
                    
                    # Apply metadata filtering
                    doc_metadata = getattr(doc, "metadata", {})
                    if not metadata_filters or self.matches_metadata_filters(doc_metadata, metadata_filters):
                        # Normalize BM25 score to 0-1 range using centralized function
                        normalized_score = normalize_bm25_score(score)

                        # Add keyword search metadata using efficient lazy copying
                        doc.metadata = enrich_metadata_efficiently(
                            doc_metadata,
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
    async def fetch_document_by_id(self, doc_id: str) -> Document:
        """
        Fetch a Document object from the database by ID.

        Retrieves the full document with all metadata from storage.
        This method must be implemented by the specific vector database.

        Args:
            doc_id: Document identifier

        Returns:
            Document object with full metadata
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
            # Fallback: if semantic returns nothing (e.g., small corpus/strict threshold), use keyword
            if not results:
                results = await self._keyword_search(query, top_k * 2, metadata_filters)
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

            semantic_results, keyword_results = await asyncio.gather(semantic_task, keyword_task)

            # Optional secondary field fusion: title embeddings
            # If backend has a title index and alpha_title specified via kwargs, we can blend
            if title_alpha is not None and hasattr(self, "title_index") and self.title_index is not None:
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
                            doc = self.doc_map.get(int(fid)) if hasattr(self, "doc_map") else None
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
                    logger.warning(f"Title alpha blending failed (title_alpha={ta}): {e}")

            # Generic per-field FAISS indices blending
            if field_alphas:
                # Guardrail: normalize alphas so total contribution <= 1 when combined with title_alpha
                try:
                    local_field_alphas = dict(field_alphas or {})
                    ta = float(title_alpha) if title_alpha is not None else 0.0
                    total = sum(float(v) for v in local_field_alphas.values()) + max(0.0, ta)
                    if total > 1.0 and total > 0.0:
                        scale = (1.0 - max(0.0, ta)) / max(1e-6, (total - max(0.0, ta)))
                        logger.debug(f"Normalizing field alphas: total={total:.3f}, scale={scale:.3f}")
                        for k in list(local_field_alphas.keys()):
                            try:
                                local_field_alphas[k] = max(0.0, float(local_field_alphas[k]) * scale)
                            except Exception:
                                local_field_alphas[k] = 0.0
                    field_alphas = local_field_alphas
                except Exception:
                    pass
                # FAISS per-field indices path
                if hasattr(self, "field_indices") and isinstance(self.field_indices, dict):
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
                            # Apply blending for this field with normalization guard
                            af = max(0.0, min(1.0, float(alpha_field)))
                            for i, (doc, s) in enumerate(semantic_results):
                                fs = field_scores.get(doc.id, 0.0)
                                semantic_results[i] = (doc, (1.0 - af) * s + af * fs)
                    except Exception:
                        # Fallback 3: Derive neighbors from ID pattern and in-memory map (prefix + numeric suffix)
                        try:
                            pid = getattr(doc, "id", "")
                            if pid and "_" in pid and hasattr(self, "doc_content_map"):
                                prefix = pid.rsplit("_", 1)[0] + "_"
                                try:
                                    center = int(pid.split("_")[-1])
                                except Exception:
                                    center = int(center_index) if isinstance(center_index, int) else 0
                                # Collect candidates from in-memory map
                                candidates = []
                                for did, d in getattr(self, "doc_content_map", {}).items():  # type: ignore
                                    if isinstance(did, str) and did.startswith(prefix):
                                        try:
                                            idx = int(did[len(prefix) :])
                                        except Exception:
                                            continue
                                        candidates.append((idx, d))
                                if candidates:
                                    candidates.sort(key=lambda t: t[0])
                                    # Build window
                                    start_i = max(0, center - context_window)
                                    end_i = center + context_window
                                    for idx, ch in candidates:
                                        if idx < start_i or idx > end_i:
                                            continue
                                        if getattr(ch, "id", None) in expanded_docs:
                                            continue
                                        # Prepare metadata
                                        if hasattr(ch.metadata, "model_dump"):
                                            md = ch.metadata.model_dump()
                                        elif isinstance(ch.metadata, dict):
                                            md = dict(ch.metadata)
                                        else:
                                            md = dict(ch.metadata) if ch.metadata else {}
                                        dist = abs(idx - center)
                                        md["is_context_chunk"] = (dist != 0)
                                        md["context_distance"] = dist
                                        # Preserve source marker from primary
                                        src_val = doc.metadata.get("source") if hasattr(doc.metadata, "get") else getattr(doc.metadata, "source", None)
                                        if src_val:
                                            md["source"] = src_val
                                            md["search_source"] = src_val
                                        expanded_results.append((Document(id=ch.id, content=ch.content, metadata=md), get_context_score(score, dist) if dist else score))
                                        expanded_docs.add(ch.id)
                        except Exception:
                            pass
                # PGVector per-field columns path via helper method
                elif hasattr(self, "get_field_scores") and callable(self.get_field_scores):
                    try:
                        # For each field, fetch scores from DB and blend
                        for field, alpha_field in field_alphas.items():
                            q_emb = None
                            if query_field_embeddings and field in query_field_embeddings:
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
            results = self.fusion_strategy.fuse(semantic_results, keyword_results, alpha=alpha, rrf_k=rrf_k)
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
                    md = getattr(doc, "metadata")
                    if md is None:
                        raise ValueError(f"Document missing required metadata. Doc ID: {getattr(doc, 'id', 'unknown')}")
                    if hasattr(doc, "metadata"):
                        md_copy = md.model_copy() if hasattr(md, "model_copy") else dict(md)
                    else:
                        md_copy = {}
                    # Determine source - MUST be semantic, keyword, or both (no fallbacks!)
                    if len(srcs) > 1:
                        source_val = "both"
                    elif len(srcs) == 1:
                        source_val = srcs[0]
                    else:
                        # Document not in either semantic or keyword results - this is a bug!
                        raise ValueError(
                            f"Document {did} not found in semantic or keyword results. "
                            f"This indicates a fusion bug. sem_ids={len(sem_ids)}, kw_ids={len(kw_ids)}"
                        )
                    # Always put source field and search scores at top level for retrieval tool compatibility
                    if hasattr(md_copy, "custom"):
                        # For DocumentMetadata objects, set source and scores at top level
                        setattr(md_copy, "source", source_val)
                        
                        # Move critical search scores from custom to top level
                        custom = dict(getattr(md_copy, "custom", {}) or {})
                        custom.update({"source": source_val})
                        
                        # Copy search scores to top level if they exist in custom
                        for score_field in ["semantic_score", "bm25_normalized_score", "bm25_score", "semantic_normalized_score"]:
                            if score_field in custom:
                                setattr(md_copy, score_field, custom[score_field])
                        
                        md_copy.custom = custom
                    else:
                        # For dict metadata, set at top level  
                        md_copy["source"] = source_val
                        
                        # Move search scores from custom to top level if they exist
                        custom = md_copy.get("custom", {})
                        if isinstance(custom, dict):
                            for score_field in ["semantic_score", "bm25_normalized_score", "bm25_score", "semantic_normalized_score"]:
                                if score_field in custom:
                                    md_copy[score_field] = custom[score_field]
                    doc.metadata = md_copy
                    enriched.append((doc, score))
                results = enriched
            except Exception as e:
                # Don't swallow exceptions - we need to know what's broken!
                logger.error(f"Error enriching search results with source metadata: {e}", exc_info=True)
                raise  # Re-raise so we can fix the bug

        # (Moved) context window expansion happens after freshness/boosting for all search types

        # Optional freshness/time-decay boosting
        if freshness_boost:
            import math
            from datetime import datetime, timezone

            now = datetime.now(timezone.utc)
            half_life = freshness_half_life_days or 30.0
            decay_lambda = math.log(2) / max(half_life, 1e-6)
            boosted = []
            for doc, score in results:
                md = getattr(doc, "metadata")
                if md is None:
                    raise ValueError(f"Document missing required metadata for freshness calculation. Doc ID: {getattr(doc, 'id', 'unknown')}")
                date_str = md.get("modified_date") or md.get("created_date")
                if date_str:
                    try:
                        # Parse ISO date
                        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                        age_days = max((now - dt).total_seconds() / 86400.0, 0.0)
                        freshness = math.exp(-decay_lambda * age_days)
                        score *= freshness  # Apply pure freshness decay without artificial clamping
                    except Exception:
                        pass
                boosted.append((doc, score))
            results = boosted

        # Unified context window expansion (applies to semantic, keyword, and hybrid)
        if context_window > 0:
            logger.info(f"[CONTEXT WINDOW] Expanding with window={context_window}")
            logger.info(f"[CONTEXT WINDOW] Input results: {len(results)}")
            logger.info(f"[CONTEXT WINDOW] source_doc_map size: {len(self.source_doc_map)}")
            logger.info(f"[CONTEXT WINDOW] source_doc_map keys: {list(self.source_doc_map.keys())[:5]}")
            results = await self._expand_context_window(results, context_window)
            logger.info(f"[CONTEXT WINDOW] Output results: {len(results)}")
            
            # Re-apply source metadata to all results (including context chunks)
            # The context expansion creates new Documents that need source fields
            enriched_results = []
            for doc, score in results:
                # Ensure source field exists (critical for retrieval tool)
                metadata = getattr(doc, "metadata")
                if metadata:
                    # Check if source field already exists
                    source_val = None
                    if hasattr(metadata, "source") and metadata.source:
                        source_val = metadata.source
                    elif hasattr(metadata, "get") and metadata.get("source"):
                        source_val = metadata.get("source")
                    elif hasattr(metadata, "custom"):
                        custom = getattr(metadata, "custom", {})
                        source_val = custom.get("source") if isinstance(custom, dict) else None
                    
                    # If no source field, this is a context chunk - infer from available scores
                    if not source_val:
                        has_semantic = (
                            (hasattr(metadata, "semantic_score") and metadata.semantic_score is not None) or
                            (hasattr(metadata, "get") and metadata.get("semantic_score") is not None) or
                            (hasattr(metadata, "custom") and 
                             isinstance(getattr(metadata, "custom", {}), dict) and
                             getattr(metadata, "custom", {}).get("semantic_score") is not None)
                        )
                        has_keyword = (
                            (hasattr(metadata, "bm25_normalized_score") and metadata.bm25_normalized_score is not None) or
                            (hasattr(metadata, "get") and metadata.get("bm25_normalized_score") is not None) or
                            (hasattr(metadata, "custom") and 
                             isinstance(getattr(metadata, "custom", {}), dict) and
                             getattr(metadata, "custom", {}).get("bm25_normalized_score") is not None)
                        )
                        if has_semantic and has_keyword:
                            source_val = "both"
                        elif has_semantic:
                            source_val = "semantic"
                        elif has_keyword:
                            source_val = "keyword"
                        else:
                            source_val = "semantic"
                        # Set source field at top level
                        if hasattr(metadata, "source"):
                            metadata.source = source_val
                        elif hasattr(metadata, "__setitem__"):
                            metadata["source"] = source_val
                enriched_results.append((doc, score))
            results = enriched_results

        # Sort results; apply top_k only when not using context expansion
        results.sort(key=lambda x: x[1], reverse=True)
        if context_window > 0:
            return results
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
            source_chunks: list[Document] | None = None

            if source_file and source_file in self.source_doc_map:
                source_chunks = self.source_doc_map[source_file]
            else:
                # Fallback: fetch from backend using document_id when BM25 map is empty or missing
                document_id = doc.metadata.get("document_id")
                if document_id:
                    try:
                        if hasattr(self, "fetch_document_chunks"):
                            source_chunks = await self.fetch_document_chunks(document_id)  # type: ignore[attr-defined]
                        elif hasattr(self, "fetch_neighbor_chunks"):
                            # As a last resort, fetch a big window around current index
                            center = int(doc.metadata.get("chunk_index", 0) or 0)
                            source_chunks = await self.fetch_neighbor_chunks(document_id, center, max(5, context_window))  # type: ignore[attr-defined]
                        else:
                            source_chunks = None
                    except Exception:
                        source_chunks = None

            if source_chunks:

                # Find the primary document in source chunks
                primary_index = next(
                    (i for i, source_doc in enumerate(source_chunks) if source_doc.id == doc.id),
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
                                chunk_score = get_context_score(score, distance_from_match)

                            # Mark context chunks in metadata using efficient lazy copying
                            from framework.knowledge.internals.metadata_utils import (
                                enrich_metadata_efficiently,
                            )

                            # Create mutable metadata dict for context chunk
                            if hasattr(chunk.metadata, "model_dump"):
                                chunk_metadata = chunk.metadata.model_dump()
                            elif isinstance(chunk.metadata, dict):
                                chunk_metadata = dict(chunk.metadata)
                            else:
                                chunk_metadata = dict(chunk.metadata) if chunk.metadata else {}
                            
                            # Add context markers
                            chunk_metadata["is_context_chunk"] = (i != primary_index)
                            chunk_metadata["context_distance"] = abs(i - primary_index)

                            # Copy search metadata from primary result to context chunk
                            primary_metadata = doc.metadata
                            
                            # Get source from primary (with proper type handling)
                            if hasattr(primary_metadata, "get"):
                                source = primary_metadata.get("source")
                            else:
                                source = getattr(primary_metadata, "source", None)
                            
                            if not source:
                                raise ValueError(f"Primary result missing 'source' for context expansion. Doc ID: {doc.id}")
                            
                            # Copy essential fields
                            chunk_metadata["source"] = source
                            chunk_metadata["search_source"] = source
                            
                            # Copy scores if available
                            for score_field in ["semantic_score", "bm25_score", "bm25_normalized_score", "score"]:
                                if hasattr(primary_metadata, "get"):
                                    val = primary_metadata.get(score_field)
                                else:
                                    val = getattr(primary_metadata, score_field, None)
                                
                                if val is not None:
                                    chunk_metadata[score_field] = val

                            context_doc = Document(
                                id=chunk.id,
                                content=chunk.content,
                                metadata=chunk_metadata,
                            )

                            expanded_results.append((context_doc, chunk_score))
                            expanded_docs.add(chunk.id)
                else:
                    # Fallback 2: Try DB neighbor fetch using document_id and chunk_index from metadata
                    try:
                        document_id = doc.metadata.get("document_id")
                        center_index = doc.metadata.get("chunk_index", 0)
                        if document_id and hasattr(self, "fetch_neighbor_chunks"):
                            neighbor_chunks = await self.fetch_neighbor_chunks(document_id, int(center_index), context_window)  # type: ignore[attr-defined]
                            # Recompute primary within returned neighbors
                            p_idx = next((i for i, c in enumerate(neighbor_chunks) if c.id == doc.id), 0)
                            for i, chunk in enumerate(neighbor_chunks):
                                if chunk.id in expanded_docs:
                                    continue
                                if i == p_idx:
                                    cscore = score
                                else:
                                    cscore = get_context_score(score, abs(i - p_idx))
                                # Mark metadata flags
                                if hasattr(chunk.metadata, "model_dump"):
                                    md = chunk.metadata.model_dump()
                                elif isinstance(chunk.metadata, dict):
                                    md = dict(chunk.metadata)
                                else:
                                    md = dict(chunk.metadata) if chunk.metadata else {}
                                md["is_context_chunk"] = (i != p_idx)
                                md["context_distance"] = abs(i - p_idx)
                                # Preserve source field from primary if present
                                pmeta = doc.metadata
                                src_val = pmeta.get("source") if hasattr(pmeta, "get") else getattr(pmeta, "source", None)
                                if src_val:
                                    md["source"] = src_val
                                    md["search_source"] = src_val
                                context_doc = Document(id=chunk.id, content=chunk.content, metadata=md)  # type: ignore
                                expanded_results.append((context_doc, cscore))
                                expanded_docs.add(chunk.id)
                    except Exception:
                        pass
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
