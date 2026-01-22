"""
Reciprocal Rank Fusion (RRF) for combining semantic and keyword search results.
Verified: rank-bm25 v0.2.2
"""

import logging
from collections import defaultdict
from typing import Any

from framework.knowledge.base import Document
from framework.knowledge.search_config import get_fusion_config
from framework.knowledge.internals.metadata_utils import enrich_metadata_efficiently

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

    try:
        import numpy as np
        
        docs = [doc for doc, _ in results]
        embedding_dim = len(query_embedding)
        
        doc_embeddings = []
        for doc in docs:
            try:
                emb = await embedder.embed_documents([doc.content[:10000]])
                doc_embeddings.append(emb[0] if emb else [0.0] * embedding_dim)
            except Exception:
                doc_embeddings.append([0.0] * embedding_dim)
        
        query_emb = np.array(query_embedding)
        selected_docs = []
        remaining_indices = list(range(len(results)))
        mmr_scores = []
        
        while remaining_indices and (top_k is None or len(selected_docs) < top_k):
            best_score = -float("inf")
            best_idx = None

            for idx in remaining_indices:
                doc_emb = np.array(doc_embeddings[idx])
                relevance = np.dot(query_emb, doc_emb) / (np.linalg.norm(query_emb) * np.linalg.norm(doc_emb))
                
                max_similarity = max(
                    (np.dot(doc_emb, np.array(doc_embeddings[s])) / 
                     (np.linalg.norm(doc_emb) * np.linalg.norm(doc_embeddings[s])))
                    for s in selected_docs
                ) if selected_docs else 0.0
                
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
            doc.metadata = enrich_metadata_efficiently(
                doc.metadata,
                {},
                {
                    "mmr_score": float(mmr_scores[i]),
                    "mmr_lambda": lambda_param,
                    "original_score": original_score,
                },
            ).materialized
            mmr_results.append((doc, mmr_scores[i]))
        
        return mmr_results
    except Exception as e:
        logger.warning(f"MMR failed: {e}")
        return results[:top_k] if top_k else results


class ReciprocalRankFusion:
    """RRF: RRF_score = sum(1 / (k + rank_i))"""

    def __init__(self, k: int = None, semantic_weight: float = None, keyword_weight: float = None):
        fusion_config = get_fusion_config("reciprocal_rank_fusion")
        self.k = k or fusion_config.k_parameter
        self.semantic_weight = semantic_weight or fusion_config.semantic_weight
        self.keyword_weight = keyword_weight or fusion_config.keyword_weight

    def fuse(self, semantic_results: list[tuple[Document, float]], keyword_results: list[tuple[Document, float]], **kwargs) -> list[tuple[Document, float]]:
        doc_map: dict[str, Document] = {}
        rrf_scores: dict[str, float] = defaultdict(float)
        source_info: dict[str, list[str]] = defaultdict(list)
        
        explicit_k = kwargs.get("rrf_k")
        if explicit_k:
            try:
                local_k = max(int(explicit_k), 1)
            except:
                local_k = self.k or 60
        else:
            max_results = max(len(semantic_results), len(keyword_results))
            local_k = max(max_results, min(2 * max_results, 60)) if max_results > 0 else self.k or 60
        
        alpha = kwargs.get("alpha")
        if alpha:
            try:
                alpha = float(alpha)
                semantic_w, keyword_w = (alpha, 1.0 - alpha) if 0.0 <= alpha <= 1.0 else (self.semantic_weight, self.keyword_weight)
            except:
                semantic_w = self.semantic_weight
                keyword_w = self.keyword_weight
        else:
            semantic_w = self.semantic_weight
            keyword_w = self.keyword_weight
        
        semantic_metadata: dict[str, dict[str, Any]] = {}
        keyword_metadata: dict[str, dict[str, Any]] = {}
        
        for rank, (doc, _score) in enumerate(semantic_results, 1):
            doc_id = self._get_doc_id(doc)
            if doc_id not in doc_map:
                doc_map[doc_id] = doc
            semantic_metadata[doc_id] = {k: v for k, v in doc.metadata.items() if 'semantic' in k.lower()}
            rrf_scores[doc_id] += semantic_w * (1.0 / (local_k + rank))
            source_info[doc_id].append("semantic")

        for rank, (doc, _score) in enumerate(keyword_results, 1):
            doc_id = self._get_doc_id(doc)
            if doc_id not in doc_map:
                doc_map[doc_id] = doc
            keyword_metadata[doc_id] = {k: v for k, v in doc.metadata.items() if 'bm25' in k.lower() or 'keyword' in k.lower()}
            rrf_scores[doc_id] += keyword_w * (1.0 / (local_k + rank))
            source_info[doc_id].append("keyword")

        fused_results = []
        for doc_id, rrf_score in rrf_scores.items():
            doc = doc_map[doc_id]
            sources = source_info[doc_id]
            source = "both" if len(sources) > 1 else ("semantic" if "semantic" in sources else "keyword")
            
            doc.metadata = enrich_metadata_efficiently(
                doc.metadata,
                {},
                {
                    **semantic_metadata.get(doc_id, {}),
                    **keyword_metadata.get(doc_id, {}),
                    "rrf_score": rrf_score,
                    "fusion_sources": sources,
                    "source": source,
                },
            ).materialized
            fused_results.append((doc, rrf_score))

        # Deterministic sort: score desc, document id asc
        fused_results.sort(
            key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", "")))
        )
        return fused_results

    def _get_doc_id(self, doc: Document) -> str:
        return doc.id if hasattr(doc, "id") else doc.metadata.get("id", str(hash(doc.content)))


def fuse_cross_kb_results(
    per_kb_results: list[tuple[str, list[Document]]],
    k: int = 60,
) -> list[Document]:
    """
    Apply Reciprocal Rank Fusion across multiple knowledge base result lists.
    
    This is the canonical cross-KB fusion implementation. Use this for any
    multi-KB search scenario to ensure consistent ranking behavior.
    
    Args:
        per_kb_results: List of (kb_name, documents) tuples from each KB search
        k: RRF k parameter (default: 60)
        
    Returns:
        Fused and ranked list of Documents with RRF scores in metadata
    """
    doc_scores: dict[str, float] = defaultdict(float)
    doc_sources: dict[str, list[str]] = defaultdict(list)
    doc_first_obj: dict[str, Document] = {}
    
    for kb_name, docs in per_kb_results:
        for rank, doc in enumerate(docs, 1):
            # Get stable document ID
            doc_id = doc.id if hasattr(doc, "id") and doc.id else None
            if doc_id is None:
                doc_id = doc.metadata.get("id") if hasattr(doc, "metadata") else None
            if doc_id is None:
                # Fallback: content hash
                doc_id = str(hash(getattr(doc, "content", "")))
            
            # Track first occurrence of each doc
            if doc_id not in doc_first_obj:
                doc_first_obj[doc_id] = doc
            
            # Accumulate RRF score
            doc_scores[doc_id] += 1.0 / (k + rank)
            
            # Track which KBs contributed this doc
            if kb_name not in doc_sources[doc_id]:
                doc_sources[doc_id].append(kb_name)
    
    # Build fused results with enriched metadata
    fused_results: list[tuple[Document, float]] = []
    for doc_id, score in doc_scores.items():
        doc = doc_first_obj[doc_id]
        sources = doc_sources[doc_id]
        
        # Enrich metadata with fusion info
        doc.metadata = enrich_metadata_efficiently(
            doc.metadata,
            {},
            {
                "score": float(score),
                "rrf_score": float(score),
                "fusion_sources": sources,
                "kb_name": sources[0] if sources else None,
            },
        ).materialized
        
        fused_results.append((doc, score))
    
    # Deterministic sort: score desc, document id asc
    fused_results.sort(key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))))
    
    return [doc for doc, _ in fused_results]
