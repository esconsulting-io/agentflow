"""
Reciprocal Rank Fusion (RRF) for combining semantic and keyword search results.
Verified: rank-bm25 v0.2.2
"""

from collections import defaultdict
import logging
from typing import Any

import numpy as np

from framework.knowledge.base import Document
from framework.knowledge.search_config import get_fusion_config

logger = logging.getLogger(__name__)


async def apply_maximal_marginal_relevance(
    results: list[tuple[Document, float]],
    query_embedding: list[float],
    lambda_param: float = 0.5,
    top_k: int = None,
    embedder=None,
) -> list[tuple[Document, float]]:
    """
    Apply MMR to balance relevance and diversity.
    lambda_param: 1.0 = all relevance, 0.0 = all diversity
    """
    if not results or len(results) <= 1 or not embedder:
        return results[:top_k] if top_k else results

    docs = [doc for doc, _ in results]
    embedding_dim = len(query_embedding)

    # Build doc embeddings, preferring cached embeddings from metadata
    doc_embeddings = []
    for doc in docs:
        cached_embedding = doc.metadata.get("embedding")
        if cached_embedding and len(cached_embedding) == embedding_dim:
            doc_embeddings.append(cached_embedding)
        else:
            doc_embeddings.append(None)

    # Batch-embed all documents that lack cached embeddings
    docs_to_embed_indices = [i for i, emb in enumerate(doc_embeddings) if emb is None]
    if docs_to_embed_indices:
        texts = [docs[i].content[:10000] for i in docs_to_embed_indices]
        batch_embeddings = await embedder.embed_documents(texts)
        for idx, emb in zip(docs_to_embed_indices, batch_embeddings, strict=False):
            doc_embeddings[idx] = emb
        for i in range(len(doc_embeddings)):
            if doc_embeddings[i] is None:
                doc_embeddings[i] = [0.0] * embedding_dim

    query_emb = np.array(query_embedding)
    query_norm = np.linalg.norm(query_emb)
    if query_norm == 0:
        return results[:top_k] if top_k else results

    selected_docs = []
    remaining_indices = list(range(len(results)))
    mmr_scores = []

    while remaining_indices and (top_k is None or len(selected_docs) < top_k):
        best_score = -float("inf")
        best_idx = None

        for idx in remaining_indices:
            doc_emb = np.array(doc_embeddings[idx])
            doc_norm = np.linalg.norm(doc_emb)
            relevance = 0.0 if doc_norm == 0 else float(np.dot(query_emb, doc_emb) / (query_norm * doc_norm))

            max_similarity = 0.0
            if selected_docs:
                for s in selected_docs:
                    s_emb = np.array(doc_embeddings[s])
                    s_norm = np.linalg.norm(s_emb)
                    if doc_norm > 0 and s_norm > 0:
                        sim = float(np.dot(doc_emb, s_emb) / (doc_norm * s_norm))
                        if sim > max_similarity:
                            max_similarity = sim

            mmr_score = lambda_param * relevance - (1 - lambda_param) * max_similarity

            if mmr_score > best_score:
                best_score = mmr_score
                best_idx = idx

        if best_idx is not None:
            selected_docs.append(best_idx)
            remaining_indices.remove(best_idx)
            mmr_scores.append(best_score)

    mmr_results = []
    for i, doc_idx in enumerate(selected_docs):
        doc, original_score = results[doc_idx]
        doc.metadata.pop("embedding", None)
        doc.metadata = {
            **doc.metadata,
            "mmr_score": float(mmr_scores[i]),
            "mmr_lambda": lambda_param,
            "original_score": original_score,
        }
        mmr_results.append((doc, mmr_scores[i]))

    return mmr_results


class ReciprocalRankFusion:
    """RRF: RRF_score = sum(1 / (k + rank_i))"""

    def __init__(self, k: int = None, semantic_weight: float = None, keyword_weight: float = None):
        fusion_config = get_fusion_config("reciprocal_rank_fusion")
        self.k = k if k is not None else fusion_config.k_parameter
        self.semantic_weight = semantic_weight if semantic_weight is not None else fusion_config.semantic_weight
        self.keyword_weight = keyword_weight if keyword_weight is not None else fusion_config.keyword_weight

    def fuse(
        self, semantic_results: list[tuple[Document, float]], keyword_results: list[tuple[Document, float]], **kwargs
    ) -> list[tuple[Document, float]]:
        doc_map: dict[str, Document] = {}
        rrf_scores: dict[str, float] = defaultdict(float)
        source_info: dict[str, list[str]] = defaultdict(list)

        # RRF k should be a fixed constant — not dynamically adjusted based on
        # result count, which destabilizes scores across queries. k=60 is the
        # standard value (Cormack et al. 2009).
        explicit_k = kwargs.get("rrf_k")
        if explicit_k is not None:
            try:
                local_k = max(int(explicit_k), 1)
            except (ValueError, TypeError):
                local_k = self.k or 60
        else:
            local_k = self.k or 60

        alpha = kwargs.get("alpha")
        if alpha is not None:
            try:
                alpha = float(alpha)
                semantic_w, keyword_w = (
                    (alpha, 1.0 - alpha) if 0.0 <= alpha <= 1.0 else (self.semantic_weight, self.keyword_weight)
                )
            except (ValueError, TypeError):
                semantic_w = self.semantic_weight
                keyword_w = self.keyword_weight
        else:
            semantic_w = self.semantic_weight
            keyword_w = self.keyword_weight

        # Collect per-source scores for metadata
        semantic_scores: dict[str, dict[str, Any]] = {}
        keyword_scores: dict[str, dict[str, Any]] = {}

        for rank, (doc, _score) in enumerate(semantic_results, 1):
            doc_id = self._get_doc_id(doc)
            if doc_id not in doc_map:
                doc_map[doc_id] = doc
            semantic_scores[doc_id] = {k: v for k, v in doc.metadata.items() if "semantic" in k.lower()}
            rrf_scores[doc_id] += semantic_w * (1.0 / (local_k + rank))
            source_info[doc_id].append("semantic")

        for rank, (doc, _score) in enumerate(keyword_results, 1):
            doc_id = self._get_doc_id(doc)
            if doc_id not in doc_map:
                doc_map[doc_id] = doc
            keyword_scores[doc_id] = {
                k: v for k, v in doc.metadata.items() if "bm25" in k.lower() or "keyword" in k.lower()
            }
            rrf_scores[doc_id] += keyword_w * (1.0 / (local_k + rank))
            source_info[doc_id].append("keyword")

        fused_results = []
        for doc_id, rrf_score in rrf_scores.items():
            doc = doc_map[doc_id]
            sources = source_info[doc_id]
            source = "both" if len(sources) > 1 else sources[0]

            doc.metadata = {
                **doc.metadata,
                **semantic_scores.get(doc_id, {}),
                **keyword_scores.get(doc_id, {}),
                "rrf_score": rrf_score,
                "fusion_sources": sources,
                "source": source,
            }
            fused_results.append((doc, rrf_score))

        # Deterministic sort: score desc, document id asc
        fused_results.sort(key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))))
        return fused_results

    def _get_doc_id(self, doc: Document) -> str:
        return doc.id if hasattr(doc, "id") else doc.metadata.get("id", str(hash(doc.content)))


def fuse_cross_kb_results(
    per_kb_results: list[tuple[str, list[Document]]],
) -> list[Document]:
    """
    Merge results from multiple knowledge bases using actual relevance scores.

    Cross-KB documents are disjoint (each exists in exactly one KB), so rank-based
    RRF produces identical scores for every KB's top result. Instead, we use the
    absolute relevance scores already computed during within-KB search:

    - semantic_score (cosine similarity): directly comparable across KBs
    - ts_rank_score (raw ts_rank_cd): comparable keyword relevance across KBs
    - Falls back to within-KB RRF score for context chunks / edge cases

    Args:
        per_kb_results: List of (kb_name, documents) tuples from each KB search

    Returns:
        Score-ranked list of Documents with cross-KB scores in metadata
    """
    all_docs: list[Document] = []

    for kb_name, docs in per_kb_results:
        for doc in docs:
            cross_score = _extract_cross_kb_score(doc.metadata)

            doc.metadata = {
                **doc.metadata,
                "score": cross_score,
                "rrf_score": cross_score,
                "fusion_sources": [kb_name],
                "kb_name": kb_name,
            }
            all_docs.append(doc)

    # Deterministic sort: score desc, document id asc
    all_docs.sort(key=lambda d: (-float(d.metadata.get("score", 0)), str(getattr(d, "id", ""))))
    return all_docs


def _extract_cross_kb_score(metadata: dict) -> float:
    """
    Extract the best cross-KB-comparable relevance score from document metadata.

    semantic_score (cosine similarity) is the gold standard — it measures absolute
    query-document similarity in the same vector space regardless of KB.

    For keyword-only results, ts_rank_score (raw ts_rank_cd before per-KB
    normalization) is used. These values are naturally smaller than the semantic
    threshold (0.3+), so keyword-only results rank below semantic matches.
    """
    semantic = metadata.get("semantic_score")
    if semantic is not None:
        return float(semantic)

    ts_rank = metadata.get("ts_rank_score")
    if ts_rank is not None:
        return float(ts_rank)

    for key in ("original_score", "score", "rrf_score"):
        val = metadata.get(key)
        if val is not None:
            return float(val)

    return 0.0


def fuse_multi_query_results(
    query_groups: dict[str, list[tuple[Document, float]]],
    k: int = 60,
) -> list[tuple[Document, float]]:
    """
    Apply RRF fusion across results from multiple query variants.

    Args:
        query_groups: Dict mapping query strings to their (doc, score) results
        k: RRF k parameter (default: 60)

    Returns:
        Fused list of (document, rrf_score) tuples
    """
    rrf = ReciprocalRankFusion(k=k)

    doc_map: dict[str, Document] = {}
    rrf_scores: dict[str, float] = defaultdict(float)

    for query_results in query_groups.values():
        sorted_results = sorted(
            query_results,
            key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))),
        )
        for rank, (doc, _score) in enumerate(sorted_results, 1):
            doc_id = rrf._get_doc_id(doc)
            if doc_id not in doc_map:
                doc_map[doc_id] = doc
            rrf_scores[doc_id] += 1.0 / (rrf.k + rank)

    fused_results = [(doc_map[doc_id], score) for doc_id, score in rrf_scores.items()]
    fused_results.sort(key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))))
    return fused_results
