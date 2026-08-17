"""
Scoring utilities for search result boosting and blending.

Functions for freshness/time-decay boosting and source metadata enrichment.
"""

from datetime import datetime, timezone
import math

from framework.knowledge.base import Document
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def apply_freshness_boost(
    results: list[tuple[Document, float]],
    half_life_days: float = 30.0,
) -> list[tuple[Document, float]]:
    """
    Apply freshness/time-decay boosting to search results.

    More recent documents receive higher scores using exponential decay.
    """
    now = datetime.now(timezone.utc)
    decay_lambda = math.log(2) / max(half_life_days, 1e-6)

    boosted = []
    for doc, score in results:
        date_str = doc.metadata.get("modified_date") or doc.metadata.get("created_date")
        if date_str:
            try:
                dt = datetime.fromisoformat(date_str)
                age_days = max((now - dt).total_seconds() / 86400.0, 0.0)
                score *= math.exp(-decay_lambda * age_days)
            except (ValueError, TypeError):
                pass
        boosted.append((doc, score))

    return boosted


def enrich_with_source_metadata(
    results: list[tuple[Document, float]],
    semantic_results: list[tuple[Document, float]],
    keyword_results: list[tuple[Document, float]],
    get_doc_id_fn=None,
) -> list[tuple[Document, float]]:
    """
    Enrich fused search results with source metadata (semantic/keyword/both).

    Metadata is always a dict — no Pydantic model branching needed.
    """
    if get_doc_id_fn:
        sem_ids = {get_doc_id_fn(d) for d, _ in semantic_results}
        kw_ids = {get_doc_id_fn(d) for d, _ in keyword_results}
    else:
        sem_ids = {d.id for d, _ in semantic_results}
        kw_ids = {d.id for d, _ in keyword_results}

    # Build per-source score lookups
    sem_scores: dict[str, dict] = {}
    kw_scores: dict[str, dict] = {}
    for d, _ in semantic_results:
        sem_scores[d.id] = {k: v for k, v in d.metadata.items() if "semantic" in k.lower()}
    for d, _ in keyword_results:
        kw_scores[d.id] = {
            k: v
            for k, v in d.metadata.items()
            if "fts_rank" in k.lower() or "lexical_rank" in k.lower() or "keyword" in k.lower()
        }

    enriched = []
    for doc, score in results:
        did = doc.id
        in_sem = did in sem_ids
        in_kw = did in kw_ids

        if in_sem and in_kw:
            source = "both"
        elif in_sem:
            source = "semantic"
        elif in_kw:
            source = "keyword"
        else:
            raise ValueError(
                f"Document {did} not found in semantic or keyword results. "
                f"This indicates a fusion bug. sem_ids={len(sem_ids)}, kw_ids={len(kw_ids)}"
            )

        doc.metadata = {
            **doc.metadata,
            **sem_scores.get(did, {}),
            **kw_scores.get(did, {}),
            "source": source,
        }
        enriched.append((doc, score))

    return enriched
