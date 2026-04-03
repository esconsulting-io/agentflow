"""
Search configuration loader that follows the chunking_defaults.yaml pattern.

This module provides the same YAML-based configuration approach you suggested,
extending your existing configuration system for search constants.
"""

import os
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any

import yaml

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class SearchQuality(Enum):
    """Search quality presets."""

    STRICT = "strict"
    BALANCED = "balanced"
    PERMISSIVE = "permissive"
    FAST = "fast"


@dataclass
class SearchPreset:
    """Search preset configuration."""

    similarity_threshold: float
    top_k_expansion_factor: int
    enable_reranking: bool
    context_window: int
    description: str


@dataclass
class FusionConfig:
    """Result fusion configuration."""

    k_parameter: int
    semantic_weight: float
    keyword_weight: float


@dataclass
class SearchConfig:
    """Complete search configuration."""

    quality_presets: dict[str, SearchPreset]
    fusion_algorithms: dict[str, FusionConfig]
    scoring: dict[str, float]
    performance: dict[str, float]
    reliability: dict[str, float]
    tokenization: dict[str, Any]
    global_defaults: dict[str, Any]


# Cached configuration to avoid reloading YAML file (same pattern as chunking)
_cached_search_config: SearchConfig | None = None


def _load_search_config() -> SearchConfig:
    """Load search configuration from YAML file (follows chunking pattern)."""
    global _cached_search_config

    if _cached_search_config is not None:
        return _cached_search_config

    # Get the config file path (same pattern as chunking)
    config_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))  # Go up to agentflow/
    config_path = os.path.join(config_dir, "config", "search_defaults.yaml")

    try:
        with open(config_path, encoding="utf-8") as f:
            yaml_config = yaml.safe_load(f)

        # Parse quality presets
        quality_presets = {}
        for quality, preset_config in yaml_config.get("search_quality_presets", {}).items():
            quality_presets[quality] = SearchPreset(
                similarity_threshold=preset_config["similarity_threshold"],
                top_k_expansion_factor=preset_config["top_k_expansion_factor"],
                enable_reranking=preset_config["enable_reranking"],
                context_window=preset_config["context_window"],
                description=preset_config["description"],
            )

        # Parse fusion algorithms
        fusion_algorithms = {}
        for algo, algo_config in yaml_config.get("fusion_algorithms", {}).items():
            fusion_algorithms[algo] = FusionConfig(
                k_parameter=algo_config.get("k_parameter", 60),
                semantic_weight=algo_config.get("semantic_weight", 1.0),
                keyword_weight=algo_config.get("keyword_weight", 1.0),
            )

        # Parse other sections
        scoring = yaml_config.get("scoring", {})
        performance = yaml_config.get("performance", {})
        reliability = yaml_config.get("reliability", {})
        tokenization = yaml_config.get("tokenization", {})
        global_defaults = yaml_config.get("global_search_defaults", {})

        config = SearchConfig(
            quality_presets=quality_presets,
            fusion_algorithms=fusion_algorithms,
            scoring=scoring,
            performance=performance,
            reliability=reliability,
            tokenization=tokenization,
            global_defaults=global_defaults,
        )

        _cached_search_config = config
        logger.debug(f"Loaded search configuration with {len(quality_presets)} quality presets")
        return config

    except Exception as e:  # noqa: BLE001 — config load fallback to defaults
        logger.warning(f"Failed to load search config from {config_path}: {e}")
        # Fallback to minimal default config
        return _create_fallback_config()


def _create_fallback_config() -> SearchConfig:
    """Create fallback configuration if YAML loading fails."""
    return SearchConfig(
        quality_presets={
            "balanced": SearchPreset(
                similarity_threshold=0.5,
                top_k_expansion_factor=2,
                enable_reranking=True,
                context_window=1,
                description="Default balanced preset",
            )
        },
        fusion_algorithms={
            "reciprocal_rank_fusion": FusionConfig(k_parameter=60, semantic_weight=1.0, keyword_weight=1.0)
        },
        scoring={"bm25_normalization_factor": 10.0, "context_score_decay": 0.8},
        performance={"default_search_timeout": 30.0, "max_concurrent_searches": 1},
        reliability={"default_max_retries": 3, "default_retry_delay": 1.0},
        tokenization={"min_token_length": 2, "default_case_conversion": True},
        global_defaults={
            "similarity_threshold": 0.5,
            "top_k": 5,
            "search_type": "semantic",
        },
    )


# ============ PUBLIC API (follows chunking pattern) ============


def get_search_preset(quality: SearchQuality) -> SearchPreset:
    """Get search preset configuration for quality level."""
    config = _load_search_config()
    preset = config.quality_presets.get(quality.value)
    if not preset:
        logger.warning(f"Search preset '{quality.value}' not found, using balanced")
        preset = config.quality_presets.get("balanced")
    return preset


def get_fusion_config(algorithm: str = "reciprocal_rank_fusion") -> FusionConfig:
    """Get fusion algorithm configuration."""
    config = _load_search_config()
    return config.fusion_algorithms.get(algorithm, config.fusion_algorithms["reciprocal_rank_fusion"])


def get_scoring_constant(key: str, default: float = 1.0) -> float:
    """Get scoring constant by key."""
    config = _load_search_config()
    return config.scoring.get(key, default)


def get_performance_constant(key: str, default: float = 30.0) -> float:
    """Get performance constant by key."""
    config = _load_search_config()
    return config.performance.get(key, default)


def get_reliability_constant(key: str, default: float = 3.0) -> float:
    """Get reliability constant by key."""
    config = _load_search_config()
    return config.reliability.get(key, default)


def get_global_default(key: str, default: Any = None) -> Any:
    """Get global search default by key."""
    config = _load_search_config()
    return config.global_defaults.get(key, default)


def get_global_dynamic_threshold_percentile(default: Any = None) -> Any:
    """Get global default for dynamic threshold percentile."""
    config = _load_search_config()
    return config.global_defaults.get("dynamic_threshold_percentile", default)


def get_global_mmr_lambda(default: float = 0.5) -> float:
    """Get global default for MMR lambda."""
    config = _load_search_config()
    return float(config.global_defaults.get("mmr_lambda", default))


def get_search_defaults() -> dict[str, Any]:
    """
    Return the loaded search defaults as a JSON-serializable dict.

    This is intentionally a small "read-only config" surface to support an API endpoint
    and reduce duplicated defaulting logic across clients.
    """
    config = _load_search_config()
    return {
        "search_quality_presets": {k: asdict(v) for k, v in (config.quality_presets or {}).items()},
        "fusion_algorithms": {k: asdict(v) for k, v in (config.fusion_algorithms or {}).items()},
        "scoring": dict(config.scoring or {}),
        "performance": dict(config.performance or {}),
        "reliability": dict(config.reliability or {}),
        "tokenization": dict(config.tokenization or {}),
        "global_search_defaults": dict(config.global_defaults or {}),
    }


# ============ UTILITY FUNCTIONS ============


def normalize_bm25_score(raw_score: float) -> float:
    """Normalize BM25 score to 0-1 range."""
    normalization_factor = get_scoring_constant("bm25_normalization_factor", 10.0)
    max_score = get_scoring_constant("bm25_max_normalized_score", 1.0)
    return min(raw_score / normalization_factor, max_score)


def distance_to_similarity(distance: float) -> float:
    """Convert backend-specific distance to a normalized similarity in [0,1].

    Notes:
        - FAISS L2 distance: use 1 / (1 + sqrt(d))
        - Chroma default (negative dot) or cosine distance in [0,2]:
          if distance < 0, treat as negative dot => map via 1 / (1 + abs(distance))
          if 0 <= distance <= 2, treat as cosine distance => map via 1 - (distance / 2)
    """
    import math

    d = float(distance)
    # Negative distances: common in inner-product variants (e.g., -dot)
    if d < 0:
        return 1.0 / (1.0 + abs(d))
    # Small positive distances: attempt cosine distance mapping
    if 0.0 <= d <= 2.0:
        sim = 1.0 - (d / 2.0)
        # Clamp
        return max(0.0, min(1.0, sim))
    # Fallback to L2 mapping
    return 1.0 / (1.0 + math.sqrt(max(0.0, d)))


def get_context_score(base_score: float, distance_from_match: int) -> float:
    """Calculate score for context chunks based on distance from original match."""
    decay = get_scoring_constant("context_score_decay", 0.8)
    return base_score * (decay**distance_from_match)


def validate_search_config(config: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize search configuration."""
    validated = config.copy()
    global_config = _load_search_config()

    # Ensure similarity threshold is in valid range
    threshold = validated.get("similarity_threshold", global_config.global_defaults["similarity_threshold"])
    validated["similarity_threshold"] = max(0.0, min(1.0, threshold))

    # Ensure positive top_k
    top_k = validated.get("top_k", global_config.global_defaults["top_k"])
    validated["top_k"] = max(1, top_k)

    # Ensure valid context window
    context_window = validated.get("context_window", global_config.global_defaults.get("context_window", 0))
    validated["context_window"] = max(0, min(5, context_window))

    return validated
