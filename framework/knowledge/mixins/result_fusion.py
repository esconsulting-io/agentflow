"""Reciprocal Rank Fusion (RRF) for combining semantic and lexical results."""

from collections import defaultdict
import hashlib
from typing import Any

import numpy as np

from framework.knowledge.base import Document
from framework.knowledge.search_config import get_fusion_config
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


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

    def _strip_embeddings(items: list[tuple[Document, float]]) -> list[tuple[Document, float]]:
        for doc, _score in items:
            doc.metadata.pop("embedding", None)
        return items

    if not results or len(results) <= 1:
        return _strip_embeddings(results[:top_k] if top_k else results)

    if not embedder:
        return _strip_embeddings(results[:top_k] if top_k else results)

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

    query_emb = np.array(query_embedding)
    query_norm = np.linalg.norm(query_emb)
    if query_norm == 0:
        return _strip_embeddings(results[:top_k] if top_k else results)

    selected_docs = []
    remaining_indices = list(range(len(results)))
    mmr_scores = []

    while remaining_indices and (top_k is None or len(selected_docs) < top_k):
        best_score = -float("inf")
        best_idx = None

        for idx in remaining_indices:
            # Docs without an embedding cannot be scored. A 0.0 sentinel would
            # outrank genuinely-scored docs whose MMR score goes negative under
            # low lambda, so exclude them from selection entirely; they are
            # appended after all scored docs below (original order preserved).
            if doc_embeddings[idx] is None:
                continue
            doc_emb = np.array(doc_embeddings[idx])
            doc_norm = np.linalg.norm(doc_emb)
            relevance = 0.0 if doc_norm == 0 else float(np.dot(query_emb, doc_emb) / (query_norm * doc_norm))

            # ``selected_docs`` only ever holds embedded docs (un-embeddable
            # ones are never selected), so every entry has an embedding here.
            max_similarity = 0.0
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

        if best_idx is None:
            # Only un-embeddable docs remain; stop scoring and let them fall
            # through to the tail-append below.
            break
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

    # Append un-embeddable docs (in original order) after all genuinely-scored
    # docs, up to top_k. They carry no MMR score, so they rank last by their
    # original relevance score.
    if top_k is None or len(mmr_results) < top_k:
        for idx in remaining_indices:
            if doc_embeddings[idx] is not None:
                continue
            doc, original_score = results[idx]
            doc.metadata.pop("embedding", None)
            doc.metadata = {**doc.metadata, "mmr_lambda": lambda_param, "original_score": original_score}
            mmr_results.append((doc, original_score))
            if top_k is not None and len(mmr_results) >= top_k:
                break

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
        seen_semantic: set[str] = set()
        seen_keyword: set[str] = set()

        semantic_rank = 0
        for doc, _score in semantic_results:
            doc_id = self._get_doc_id(doc)
            if doc_id in seen_semantic:
                continue
            seen_semantic.add(doc_id)
            semantic_rank += 1
            if doc_id not in doc_map:
                doc_map[doc_id] = doc
            semantic_scores[doc_id] = {k: v for k, v in doc.metadata.items() if "semantic" in k.lower()}
            rrf_scores[doc_id] += semantic_w * (1.0 / (local_k + semantic_rank))
            source_info[doc_id].append("semantic")

        keyword_rank = 0
        for doc, _score in keyword_results:
            doc_id = self._get_doc_id(doc)
            if doc_id in seen_keyword:
                continue
            seen_keyword.add(doc_id)
            keyword_rank += 1
            if doc_id not in doc_map:
                doc_map[doc_id] = doc
            keyword_scores[doc_id] = {
                k: v
                for k, v in doc.metadata.items()
                if "fts_rank" in k.lower() or "lexical_rank" in k.lower() or "keyword" in k.lower()
            }
            rrf_scores[doc_id] += keyword_w * (1.0 / (local_k + keyword_rank))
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
        return _chunk_dedup_key(doc)


def _chunk_dedup_key(doc: Document) -> str:
    """
    Stable chunk identity for within-KB and cross-KB dedup.

    The same chunk ingested into multiple KBs must collapse to one entry.
    ``document_id`` + ``chunk_index`` is the canonical chunk identity (set at
    ingestion in knowledge_base.py). When either is absent the per-KB
    ``Document.id`` is a fresh UUID and cannot match across KBs, so fall back
    to a content hash, which is stable for byte-identical chunks.
    """
    metadata = doc.metadata or {}
    document_id = metadata.get("document_id")
    chunk_index = metadata.get("chunk_index")
    if chunk_index is None:
        chunk_index = metadata.get("chunk_number")
    if document_id not in (None, "") and chunk_index is not None:
        return f"docid::{document_id}::{chunk_index}"
    return f"content::{hashlib.sha256((doc.content or '').encode('utf-8')).hexdigest()}"


def fuse_cross_kb_results(
    per_kb_results: list[tuple[str, list[Document]]],
) -> list[Document]:
    """
    Fuse results from multiple knowledge bases by per-KB rank (RRF).

    There is no commensurate way to compare raw relevance scores across
    heterogeneous KBs: cosine ``semantic_score`` and ``ts_rank_cd``
    ``ts_rank_score`` live on different scales, and re-sorting on them also
    discards each KB's upstream ordering. Instead, each KB's list arrives in
    its final intended order (post-rerank and, for semantic-only searches,
    post-MMR — see ``KnowledgeBase.search``) and is fused with Reciprocal Rank Fusion::

        score = Σ_kb 1 / (k + rank_in_that_kb)

    ``k`` is the same RRF constant used for within-KB fusion
    (``ReciprocalRankFusion().k``) — one source of truth.

    Chunks are deduplicated by stable identity (see ``_chunk_dedup_key``);
    the best-RRF-positioned instance is kept and KB provenance is unioned into
    ``fusion_sources``. A single KB through this path is an order-preserving
    no-op (one rank list → RRF is strictly monotonic in rank).

    Args:
        per_kb_results: List of (kb_name, documents) tuples, each list already
            in that KB's final order.

    Returns:
        Rank-fused list of Documents with ``rrf_score`` and unioned
        ``fusion_sources`` in metadata.
    """
    k = ReciprocalRankFusion().k

    rrf_scores: dict[str, float] = defaultdict(float)
    chosen_doc: dict[str, Document] = {}
    chosen_rank: dict[str, int] = {}
    source_kbs: dict[str, list[str]] = defaultdict(list)

    for kb_name, docs in per_kb_results:
        seen_in_kb: set[str] = set()
        kb_rank = 0
        for doc in docs:
            key = _chunk_dedup_key(doc)
            if key in seen_in_kb:
                continue
            seen_in_kb.add(key)
            kb_rank += 1
            rrf_scores[key] += 1.0 / (k + kb_rank)
            if kb_name not in source_kbs[key]:
                source_kbs[key].append(kb_name)
            # Keep the instance with the strongest single-KB rank (smallest
            # rank). RRF score is the sum across KBs; the kept Document is
            # the best-positioned occurrence so its content/metadata is the
            # one most relevant to the query.
            if key not in chosen_doc or kb_rank < chosen_rank[key]:
                chosen_doc[key] = doc
                chosen_rank[key] = kb_rank

    fused: list[Document] = []
    for key, score in rrf_scores.items():
        doc = chosen_doc[key]
        sources = source_kbs[key]
        doc.metadata = {
            **doc.metadata,
            "score": score,
            "rrf_score": score,
            "fusion_sources": sources,
            "kb_name": sources[0],
        }
        fused.append(doc)

    # Deterministic tie-break: RRF score desc, then stable dedup key asc.
    fused.sort(key=lambda d: (-float(d.metadata.get("rrf_score", 0.0)), _chunk_dedup_key(d)))
    return fused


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
        seen_in_query: set[str] = set()
        query_rank = 0
        for doc, _score in sorted_results:
            doc_id = rrf._get_doc_id(doc)
            if doc_id in seen_in_query:
                continue
            seen_in_query.add(doc_id)
            query_rank += 1
            if doc_id not in doc_map:
                doc_map[doc_id] = doc
            rrf_scores[doc_id] += 1.0 / (rrf.k + query_rank)

    fused_results = [(doc_map[doc_id], score) for doc_id, score in rrf_scores.items()]
    fused_results.sort(key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))))
    return fused_results
