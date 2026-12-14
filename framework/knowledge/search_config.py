# pyright: reportReturnType=false
"""
Search configuration loader that follows the chunking_defaults.yaml pattern.

This module provides the same YAML-based configuration approach you suggested,
extending your existing configuration system for search constants.
"""

from dataclasses import dataclass
import functools
import os
from typing import Any

import yaml

from framework.observability.enhanced_logger import get_logger
from framework.security.redaction import exception_log_data

logger = get_logger()
MAX_NEIGHBORING_CHUNKS = 10


@dataclass
class FusionConfig:
    """Result fusion configuration.

    Semantic/keyword balance is controlled solely by the per-request
    ``alpha`` parameter, so only the RRF ``k`` constant lives here.
    """

    k_parameter: int


@dataclass
class SearchConfig:
    """Complete search configuration."""

    fusion_algorithms: dict[str, FusionConfig]
    scoring: dict[str, float]
    performance: dict[str, float]
    global_defaults: dict[str, Any]


_SEARCH_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))),  # Go up to repository root.
    "config",
    "search_defaults.yaml",
)


@functools.cache
def _read_search_config() -> SearchConfig:
    """Parse the search YAML once per process; a failure raises and is retried on the next call."""
    with open(_SEARCH_CONFIG_PATH, encoding="utf-8") as f:
        yaml_config = yaml.safe_load(f)

    # Parse fusion algorithms
    fusion_algorithms = {}
    for algo, algo_config in yaml_config.get("fusion_algorithms", {}).items():
        fusion_algorithms[algo] = FusionConfig(k_parameter=algo_config.get("k_parameter", 60))

    # Parse other sections
    scoring = yaml_config.get("scoring", {})
    performance = yaml_config.get("performance", {})
    global_defaults = yaml_config.get("global_search_defaults", {})

    return SearchConfig(
        fusion_algorithms=fusion_algorithms,
        scoring=scoring,
        performance=performance,
        global_defaults=global_defaults,
    )


def _load_search_config() -> SearchConfig:
    """Load search configuration from YAML file (follows chunking pattern); defaults when it cannot be read."""
    try:
        return _read_search_config()

    except Exception as e:  # noqa: BLE001 — config load fallback to defaults
        logger.warning(
            "Failed to load search config",
            event="kb.search_config.load_failed",
            data={"config_path": str(_SEARCH_CONFIG_PATH), **exception_log_data(e)},
            exc_info=True,
        )
        # Fallback to minimal default config
        return _create_fallback_config()


def _create_fallback_config() -> SearchConfig:
    """Create fallback configuration if YAML loading fails."""
    return SearchConfig(
        fusion_algorithms={"reciprocal_rank_fusion": FusionConfig(k_parameter=60)},
        scoring={"context_score_decay": 0.8},
        performance={},
        global_defaults={
            "similarity_threshold": 0.45,
            "top_k": 5,
            "search_type": "semantic",
        },
    )


# ============ PUBLIC API (follows chunking pattern) ============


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


def get_global_default(key: str, default: Any = None) -> Any:
    """Get global search default by key."""
    config = _load_search_config()
    return config.global_defaults.get(key, default)


def get_global_mmr_lambda(default: float = 0.5) -> float:
    """Get global default for MMR lambda."""
    config = _load_search_config()
    return float(config.global_defaults.get("mmr_lambda", default))


# ============ UTILITY FUNCTIONS ============


def get_context_score(base_score: float, distance_from_match: int) -> float:
    """Calculate score for context chunks based on distance from original match."""
    decay = get_scoring_constant("context_score_decay", 0.8)
    return base_score * (decay**distance_from_match)


def validate_search_config(config: dict[str, Any]) -> dict[str, Any]:
    """Validate search configuration and apply configured defaults."""
    validated = config.copy()
    global_config = _load_search_config()

    # Resolve omission before validating the configured or supplied threshold.
    threshold = validated.get("similarity_threshold")
    if threshold is None:
        threshold = global_config.global_defaults.get("similarity_threshold", 0.45)
    if type(threshold) not in (int, float) or not 0.0 <= threshold <= 1.0:
        raise ValueError("similarity_threshold must be a finite number between 0.0 and 1.0")
    validated["similarity_threshold"] = threshold

    top_k = validated.get("top_k")
    if top_k is None:
        top_k = global_config.global_defaults.get("top_k", 10)
    validated["top_k"] = max(1, int(top_k))

    context_window = validated.get("context_window")
    if context_window is None:
        context_window = global_config.global_defaults.get("context_window", 0)
    if isinstance(context_window, bool) or not isinstance(context_window, int):
        raise ValueError("context_window must be an integer")
    if not 0 <= context_window <= MAX_NEIGHBORING_CHUNKS:
        raise ValueError(f"context_window must be between 0 and {MAX_NEIGHBORING_CHUNKS}")
    validated["context_window"] = context_window

    return validated
