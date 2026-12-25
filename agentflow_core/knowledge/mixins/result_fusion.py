"""Reciprocal Rank Fusion of ranked lists and Maximal Marginal Relevance selection."""

from collections import defaultdict
from collections.abc import Hashable, Mapping, Sequence

import numpy as np

from agentflow_core.knowledge.document import Document
from agentflow_core.knowledge.search_config import get_fusion_config


def reciprocal_rank_fusion(
    ranked_lists: Sequence[tuple[str, float, Sequence[tuple[Document, float]]]],
    *,
    k: int | None = None,
) -> list[tuple[Document, float]]:
    """Fuse ``(name, weight, results)`` ranked lists into one list by weighted RRF.

    Each document scores ``Σ weight / (k + rank)`` over the lists that hold it, where ``rank`` is its 1-based
    position in that list and ``k`` defaults to the configured ``reciprocal_rank_fusion`` constant. A list with
    zero weight contributes nothing. Documents are identified by ``Document.id``; the first occurrence supplies
    the document and later occurrences only add metadata keys it lacks. Each fused document carries
    ``rrf_score``, ``fusion_sources`` (the names of the lists that held it, in first-seen order) and ``source``
    (that name, or ``"both"`` when more than one name contributed). Sorted by score descending then id.
    """
    local_k = get_fusion_config("reciprocal_rank_fusion").k_parameter if k is None else k
    documents: dict[str, Document] = {}
    scores: dict[str, float] = defaultdict(float)
    sources: dict[str, list[str]] = defaultdict(list)
    for name, weight, results in ranked_lists:
        if weight <= 0.0:
            continue
        seen: set[str] = set()
        for doc, _score in results:
            if doc.id in seen:
                continue
            seen.add(doc.id)
            scores[doc.id] += weight / (local_k + len(seen))
            if doc.id in documents:
                documents[doc.id].metadata = {**doc.metadata, **documents[doc.id].metadata}
            else:
                documents[doc.id] = doc
            if name not in sources[doc.id]:
                sources[doc.id].append(name)

    fused = []
    for doc_id, score in scores.items():
        doc = documents[doc_id]
        names = sources[doc_id]
        doc.metadata = {
            **doc.metadata,
            "rrf_score": score,
            "fusion_sources": names,
            "source": "both" if len(names) > 1 else names[0],
        }
        fused.append((doc, score))
    fused.sort(key=lambda item: (-item[1], item[0].id))
    return fused


def maximal_marginal_relevance(
    candidates: Sequence[tuple[Document, float]],
    embeddings: Mapping[str, list[float]],
    embedding_spaces: Mapping[str, Hashable],
    *,
    lambda_param: float,
    top_k: int,
) -> list[Document]:
    """Select up to ``top_k`` of ``(document, relevance)`` candidates, trading relevance for diversity.

    Each step picks the candidate maximizing ``λ·relevance − (1−λ)·max_similarity``, where ``max_similarity`` is
    the highest cosine between its stored vector (``embeddings``) and an already selected candidate's. Vectors of
    different ``embedding_spaces`` (models) are not comparable, so similarity is measured only within one space.
    Candidates without a stored vector are never scored; they follow the scored ones in their original order.
    """
    vectors = {doc.id: np.array(embeddings[doc.id]) for doc, _ in candidates if doc.id in embeddings}

    def cosine(left: str, right: str) -> float:
        norm = float(np.linalg.norm(vectors[left]) * np.linalg.norm(vectors[right]))
        return 0.0 if norm == 0.0 else float(np.dot(vectors[left], vectors[right]) / norm)

    def mmr_score(doc: Document, relevance: float, selected: list[tuple[Document, float]]) -> float:
        max_similarity = max(
            (
                cosine(doc.id, chosen.id)
                for chosen, _ in selected
                if embedding_spaces[chosen.id] == embedding_spaces[doc.id]
            ),
            default=0.0,
        )
        return lambda_param * relevance - (1 - lambda_param) * max_similarity

    selected: list[tuple[Document, float]] = []
    remaining = [(doc, relevance) for doc, relevance in candidates if doc.id in vectors]
    while remaining and len(selected) < top_k:
        scored = [
            (mmr_score(doc, relevance, selected), position) for position, (doc, relevance) in enumerate(remaining)
        ]
        best_score, best_position = max(scored, key=lambda item: (item[0], -item[1]))
        selected.append((remaining.pop(best_position)[0], best_score))

    relevance_by_id = {doc.id: relevance for doc, relevance in candidates}
    chosen = []
    for doc, score in selected:
        doc.metadata = {
            **doc.metadata,
            "mmr_score": float(score),
            "mmr_lambda": lambda_param,
            "original_score": relevance_by_id[doc.id],
        }
        chosen.append(doc)
    for doc, relevance in candidates:
        if len(chosen) >= top_k:
            break
        if doc.id not in vectors:
            doc.metadata = {**doc.metadata, "mmr_lambda": lambda_param, "original_score": relevance}
            chosen.append(doc)
    return chosen
