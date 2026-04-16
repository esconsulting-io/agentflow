"""
Scoring utilities for search result boosting and blending.

Functions for freshness/time-decay boosting, multi-vector field score
blending, score normalization, and source metadata enrichment.
"""

from datetime import datetime, timezone
import logging
import math

from framework.knowledge.base import Document

logger = logging.getLogger(__name__)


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
                dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                age_days = max((now - dt).total_seconds() / 86400.0, 0.0)
                score *= math.exp(-decay_lambda * age_days)
            except (ValueError, TypeError):
                pass
        boosted.append((doc, score))

    return boosted


def blend_field_scores(
    results: list[tuple[Document, float]],
    field_scores: dict[str, float],
    field_alpha: float,
) -> list[tuple[Document, float]]:
    """
    Blend per-field embedding scores into search results.

    final_score = (1 - alpha) * original_score + alpha * field_score
    """
    af = max(0.0, min(1.0, float(field_alpha)))
    return [(doc, (1.0 - af) * s + af * field_scores.get(doc.id, 0.0)) for doc, s in results]


def normalize_field_alphas(
    field_alphas: dict[str, float],
    title_alpha: float | None = None,
) -> dict[str, float]:
    """
    Normalize field alphas so total contribution <= 1 when combined with title_alpha.
    """
    local_field_alphas = dict(field_alphas or {})
    ta = float(title_alpha) if title_alpha is not None else 0.0
    total = sum(float(v) for v in local_field_alphas.values()) + max(0.0, ta)

    if total > 1.0 and total > 0.0:
        scale = (1.0 - max(0.0, ta)) / max(1e-6, (total - max(0.0, ta)))
        for k in list(local_field_alphas.keys()):
            local_field_alphas[k] = max(0.0, float(local_field_alphas[k]) * scale)

    return local_field_alphas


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
        kw_scores[d.id] = {k: v for k, v in d.metadata.items() if "bm25" in k.lower() or "keyword" in k.lower()}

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
