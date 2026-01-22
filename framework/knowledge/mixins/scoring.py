"""
Scoring utilities for search result boosting and blending.

This module contains functions for:
- Freshness/time-decay boosting
- Multi-vector field score blending
- Score normalization
"""

import logging
import math
from datetime import datetime, timezone
from typing import Any

from framework.knowledge.base import Document

logger = logging.getLogger(__name__)


def apply_freshness_boost(
    results: list[tuple[Document, float]],
    half_life_days: float = 30.0,
) -> list[tuple[Document, float]]:
    """
    Apply freshness/time-decay boosting to search results.
    
    More recent documents receive higher scores using exponential decay.
    
    Args:
        results: List of (document, score) tuples
        half_life_days: Days until score is halved (default: 30)
        
    Returns:
        List of (document, boosted_score) tuples
    """
    now = datetime.now(timezone.utc)
    decay_lambda = math.log(2) / max(half_life_days, 1e-6)
    
    boosted = []
    for doc, score in results:
        md = getattr(doc, "metadata")
        if md is None:
            raise ValueError(
                f"Document missing required metadata for freshness calculation. "
                f"Doc ID: {getattr(doc, 'id', 'unknown')}"
            )
        
        date_str = md.get("modified_date") or md.get("created_date")
        if date_str:
            try:
                # Parse ISO date
                dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                age_days = max((now - dt).total_seconds() / 86400.0, 0.0)
                freshness = math.exp(-decay_lambda * age_days)
                score *= freshness
            except Exception:
                pass
        
        boosted.append((doc, score))
    
    return boosted


def blend_title_scores(
    semantic_results: list[tuple[Document, float]],
    title_scores: dict[str, float],
    title_alpha: float,
) -> list[tuple[Document, float]]:
    """
    Blend title embedding scores into semantic search results.
    
    Args:
        semantic_results: List of (document, score) tuples from semantic search
        title_scores: Dict mapping document IDs to title similarity scores
        title_alpha: Weight for title scores (0-1)
        
    Returns:
        List of (document, blended_score) tuples
    """
    ta = float(title_alpha)
    blended = []
    for doc, s in semantic_results:
        ts = title_scores.get(doc.id, 0.0)
        blended.append((doc, (1.0 - ta) * s + ta * ts))
    return blended


def blend_field_scores(
    results: list[tuple[Document, float]],
    field_scores: dict[str, float],
    field_alpha: float,
) -> list[tuple[Document, float]]:
    """
    Blend per-field embedding scores into search results.
    
    Args:
        results: List of (document, score) tuples
        field_scores: Dict mapping document IDs to field similarity scores
        field_alpha: Weight for field scores (0-1)
        
    Returns:
        List of (document, blended_score) tuples
    """
    af = max(0.0, min(1.0, float(field_alpha)))
    blended = []
    for doc, s in results:
        fs = field_scores.get(doc.id, 0.0)
        blended.append((doc, (1.0 - af) * s + af * fs))
    return blended


def normalize_field_alphas(
    field_alphas: dict[str, float],
    title_alpha: float | None = None,
) -> dict[str, float]:
    """
    Normalize field alphas so total contribution <= 1 when combined with title_alpha.
    
    Args:
        field_alphas: Dict of field name to alpha weight
        title_alpha: Optional title alpha weight
        
    Returns:
        Normalized field_alphas dict
    """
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
    
    return local_field_alphas


def enrich_with_source_metadata(
    results: list[tuple[Document, float]],
    semantic_results: list[tuple[Document, float]],
    keyword_results: list[tuple[Document, float]],
    get_doc_id_fn: Any = None,
) -> list[tuple[Document, float]]:
    """
    Enrich search results with source metadata (semantic/keyword/both).
    
    Args:
        results: Fused search results
        semantic_results: Original semantic search results
        keyword_results: Original keyword search results
        get_doc_id_fn: Optional function to get document ID
        
    Returns:
        Results with source metadata enriched
    """
    enriched = []
    
    # Build ID sets
    if get_doc_id_fn:
        sem_ids = {get_doc_id_fn(d) for d, _ in semantic_results}
        kw_ids = {get_doc_id_fn(d) for d, _ in keyword_results}
    else:
        sem_ids = {getattr(d, "id", None) for d, _ in semantic_results}
        kw_ids = {getattr(d, "id", None) for d, _ in keyword_results}
    
    for doc, score in results:
        srcs = []
        did = getattr(doc, "id", None)
        if did in sem_ids:
            srcs.append("semantic")
        if did in kw_ids:
            srcs.append("keyword")
        
        md = getattr(doc, "metadata")
        if md is None:
            raise ValueError(
                f"Document missing required metadata. Doc ID: {getattr(doc, 'id', 'unknown')}"
            )
        
        # Create metadata copy
        if hasattr(doc, "metadata"):
            md_copy = md.model_copy() if hasattr(md, "model_copy") else dict(md)
        else:
            md_copy = {}
        
        # Determine source
        if len(srcs) > 1:
            source_val = "both"
        elif len(srcs) == 1:
            source_val = srcs[0]
        else:
            raise ValueError(
                f"Document {did} not found in semantic or keyword results. "
                f"This indicates a fusion bug. sem_ids={len(sem_ids)}, kw_ids={len(kw_ids)}"
            )
        
        # Set source field
        if hasattr(md_copy, "custom"):
            setattr(md_copy, "source", source_val)
            custom = dict(getattr(md_copy, "custom", {}) or {})
            custom.update({"source": source_val})
            for score_field in ["semantic_score", "bm25_normalized_score", "bm25_score", "semantic_normalized_score"]:
                if score_field in custom:
                    setattr(md_copy, score_field, custom[score_field])
            md_copy.custom = custom
        else:
            md_copy["source"] = source_val
            custom = md_copy.get("custom", {})
            if isinstance(custom, dict):
                for score_field in ["semantic_score", "bm25_normalized_score", "bm25_score", "semantic_normalized_score"]:
                    if score_field in custom:
                        md_copy[score_field] = custom[score_field]
        
        doc.metadata = md_copy
        enriched.append((doc, score))
    
    return enriched
