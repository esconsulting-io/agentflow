"""
Search request and response models for the knowledge base system.

This module provides structured data models for search operations.
SearchParams is the primary model for configuring KB searches.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from framework.knowledge.metadata_filters import validate_metadata_filters
from framework.knowledge.search_config import get_fusion_config, get_global_default, validate_search_config


class SearchType(Enum):
    """Supported search types for knowledge base queries."""

    SEMANTIC = "semantic"
    KEYWORD = "keyword"
    HYBRID = "hybrid"


@dataclass(frozen=True)
class SearchParams:
    """
    Encapsulates all parameters of one knowledge-base search.

    This is the primary search configuration object, providing:
    - Type safety and validation
    - Clean API ergonomics
    - All search features in one place

    Example:
        params = SearchParams(query="my question", top_k=10, search_type=SearchType.HYBRID)
        search = await search_knowledge_bases([kb], params, limit=params.top_k)
    """

    # Core parameters
    query: str = ""  # Required for search execution
    top_k: int = 10  # Maximum evidence candidates to return
    search_type: SearchType | str = SearchType.HYBRID
    similarity_threshold: float | None = None  # Uses YAML config default if None

    # Query enhancement
    # - enable_query_rewrite: single conversation-aware rewrite, runs before
    #   the pipeline, replaces the query. Requires conversation_history.
    # - enable_query_expansion: generate N diverse alternative queries via
    #   MultiQueryProcessor; each variant is searched and results fused.
    # - enable_hyde: hypothetical-answer embedding (HyDE).
    enable_query_rewrite: bool = False
    enable_query_expansion: bool = False
    enable_hyde: bool = False
    # Optional per-processor config overrides. Keys: "multi_query", "hyde".
    query_processor_config: dict[str, dict[str, Any]] | None = None
    # Recent conversation turns for conversation-aware query rewriting.
    # The rewriter ignores it when `enable_query_rewrite` is False and
    # no-ops when the list is empty.
    conversation_history: list[dict[str, Any]] | None = None

    # Result processing
    enable_mmr: bool = True  # Applied only to semantic-only search
    mmr_lambda: float = 0.5
    enable_surrounding_chunks: bool = False
    neighboring_chunks_count: int = 0

    # Filtering
    metadata_filters: dict[str, Any] | None = None
    # Runtime-owned access restrictions, separate from user metadata conditions.
    denied_resource_ids: list[str] | None = None

    # Fusion tuning
    alpha: float = 0.5  # semantic/keyword balance (0=keyword, 1=semantic)
    rrf_k: int | None = None  # None → the configured reciprocal_rank_fusion k_parameter

    # Reranking (the model itself is pinned in KB config, not per-request)
    rerank: bool | None = None

    # Multi-vector
    title_alpha: float | None = None
    field_alphas: dict[str, float] | None = None

    # Freshness
    freshness_boost: bool | None = None
    # None with freshness_boost → global_search_defaults.freshness_half_life_days
    freshness_half_life_days: float | None = None

    def __post_init__(self):
        """Validate and normalize parameters after initialization."""
        # Normalize search_type to SearchType enum
        if isinstance(self.search_type, str):
            try:
                object.__setattr__(self, "search_type", SearchType(self.search_type.lower()))
            except ValueError:
                valid_types = [t.value for t in SearchType]
                raise ValueError(f"Invalid search_type '{self.search_type}'. Valid types: {valid_types}") from None

        # Auto-enable surrounding chunks if count specified
        if self.neighboring_chunks_count > 0:
            object.__setattr__(self, "enable_surrounding_chunks", True)

        # Validate alpha range
        if not (0.0 <= self.alpha <= 1.0):
            raise ValueError("alpha must be between 0.0 and 1.0")

        if self.rrf_k is None:
            object.__setattr__(self, "rrf_k", get_fusion_config("reciprocal_rank_fusion").k_parameter)
        if isinstance(self.rrf_k, bool) or not isinstance(self.rrf_k, int) or self.rrf_k <= 0:
            raise ValueError(f"rrf_k must be a positive integer, got {self.rrf_k!r}")

        if self.freshness_boost and self.freshness_half_life_days is None:
            configured_half_life = get_global_default("freshness_half_life_days")
            if configured_half_life is None:
                raise ValueError("global_search_defaults.freshness_half_life_days is not configured")
            object.__setattr__(self, "freshness_half_life_days", float(configured_half_life))
        if self.freshness_half_life_days is not None and self.freshness_half_life_days <= 0:
            raise ValueError(f"freshness_half_life_days must be positive, got {self.freshness_half_life_days!r}")

        if self.metadata_filters is not None:
            validate_metadata_filters(self.metadata_filters)

        # Apply YAML config validation (None → uses YAML default)
        config = {
            "similarity_threshold": self.similarity_threshold,
            "top_k": self.top_k,
            "context_window": self.neighboring_chunks_count,
        }
        validated = validate_search_config(config)

        if self.similarity_threshold is None:
            object.__setattr__(self, "similarity_threshold", validated["similarity_threshold"])
        object.__setattr__(self, "top_k", validated["top_k"])
        object.__setattr__(self, "neighboring_chunks_count", validated["context_window"])


@dataclass
class ProcessedQuery:
    """
    Represents a query after processing (rewriting, expansion, etc.).
    """

    original_query: str
    processed_query: str
    processing_steps: list[str] = field(default_factory=list)
    processing_metadata: dict[str, Any] = field(default_factory=dict)

    def add_processing_step(self, step: str, details: dict[str, Any] | None = None):
        """Add a processing step with optional details."""
        self.processing_steps.append(step)
        if details:
            self.processing_metadata[step] = details
