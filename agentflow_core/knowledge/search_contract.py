"""Shared score semantics for knowledge-base search responses."""

from __future__ import annotations

from typing import Literal

ScoreKind = Literal["cosine_similarity", "bm25", "rrf"]
ThresholdAppliedTo = Literal["all_results", "semantic_branch", "none"]


def score_kind_for_search(search_type: str, *, multi_kb: bool = False) -> ScoreKind:
    """Return the meaning of the primary score exposed to a caller."""
    if multi_kb:
        return "rrf"
    if search_type == "semantic":
        return "cosine_similarity"
    if search_type == "keyword":
        return "bm25"
    if search_type == "hybrid":
        return "rrf"
    raise ValueError(f"Unsupported search type: {search_type!r}")


def threshold_applied_to(search_type: str) -> ThresholdAppliedTo:
    """Return the branch on which the request threshold was actually applied."""
    if search_type == "semantic":
        return "all_results"
    if search_type == "keyword":
        return "none"
    if search_type == "hybrid":
        return "semantic_branch"
    raise ValueError(f"Unsupported search type: {search_type!r}")


def score_explanation(search_type: str, *, multi_kb: bool = False) -> str:
    """Explain the primary score and threshold behavior in plain language."""
    if multi_kb:
        threshold = threshold_applied_to(search_type)
        if threshold == "semantic_branch":
            return (
                "Fused rank (RRF) across knowledge bases; the similarity threshold gates only the semantic branch, "
                "so lexical matches can still appear through independent PostgreSQL FTS qualification."
            )
        if threshold == "all_results":
            return "Fused rank (RRF) across knowledge bases; the similarity threshold gates each semantic result."
        return "Fused rank (RRF) across knowledge bases; no similarity threshold is applied."
    if search_type == "semantic":
        return "Cosine similarity; the similarity threshold gates all semantic results."
    if search_type == "keyword":
        return (
            "PostgreSQL FTS qualification with ts_rank_cd ordering (exposed through the BM25 compatibility field); "
            "no similarity threshold or numeric lexical cutoff is applied."
        )
    if search_type == "hybrid":
        return (
            "Fused rank (RRF); the similarity threshold gates only the semantic branch, "
            "so lexical matches can still appear through independent PostgreSQL FTS qualification."
        )
    raise ValueError(f"Unsupported search type: {search_type!r}")


def build_search_contract_metadata(
    *,
    query: str,
    search_type: str,
    limit: int,
    similarity_threshold: float | None,
    multi_kb: bool = False,
    **extra: object,
) -> dict[str, object]:
    """Build required metadata fields shared by every search surface."""
    return {
        "query": query,
        "search_type": search_type,
        "limit": limit,
        "similarity_threshold": similarity_threshold,
        "score_kind": score_kind_for_search(search_type, multi_kb=multi_kb),
        "threshold_applied_to": threshold_applied_to(search_type),
        "explanation": score_explanation(search_type, multi_kb=multi_kb),
        **extra,
    }
