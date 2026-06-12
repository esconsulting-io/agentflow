"""
Search request and response models for the knowledge base system.

This module provides structured data models for search operations.
SearchParams is the primary model for configuring KB searches.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from framework.knowledge.base import Document

# Re-export the operator sets actually accepted by the SQL compilation
# layer so the validator below and the compiler can't drift.
from framework.knowledge.mixins.metadata_filtering import _MEMBERSHIP_OPS, _RANGE_OPS
from framework.knowledge.search_config import validate_search_config


class SearchType(Enum):
    """Supported search types for knowledge base queries."""

    SEMANTIC = "semantic"
    KEYWORD = "keyword"
    HYBRID = "hybrid"


_METADATA_LOGICAL_OPERATORS = frozenset({"$and", "$or", "$not"})
# Operators accepted at the field-condition level. Range ops
# (``$gte``/``$lte``/``$gt``/``$lt``) compose numeric/date bounds;
# membership ops (``$eq``/``$ne``/``$in``/``$nin``/``$exists``) compose
# equality and presence. Both backends — the in-memory filter in
# ``framework/knowledge/mixins/metadata_filtering.py`` and the PGVector
# SQL compiler in ``framework/knowledge/vectordb/pgvector_db.py`` — accept
# the same union, so the validator can fail fast against either.
_METADATA_FIELD_OPERATORS = _RANGE_OPS | _MEMBERSHIP_OPS
_MAX_METADATA_FILTER_DEPTH = 8
_MAX_METADATA_FILTER_LIST_LENGTH = 100


def _validate_metadata_filters(
    node: Any,
    *,
    depth: int = 0,
    in_field_condition: bool = False,
) -> None:
    """Reject malformed metadata-filter trees before they reach SQL compilation."""
    if depth > _MAX_METADATA_FILTER_DEPTH:
        raise ValueError(f"metadata_filters nesting cannot exceed {_MAX_METADATA_FILTER_DEPTH} levels")

    if isinstance(node, list):
        if len(node) > _MAX_METADATA_FILTER_LIST_LENGTH:
            raise ValueError(f"metadata_filters lists cannot exceed {_MAX_METADATA_FILTER_LIST_LENGTH} items")
        for item in node:
            _validate_metadata_filters(item, depth=depth + 1, in_field_condition=False)
        return

    if not isinstance(node, dict):
        return

    for key, value in node.items():
        if key in ("$and", "$or"):
            if in_field_condition:
                raise ValueError(f"metadata filter operator {key} is only valid as a logical operator")
            if not isinstance(value, list):
                raise ValueError(f"metadata filter operator {key} expects a list")
            _validate_metadata_filters(value, depth=depth + 1, in_field_condition=False)
            continue

        if key == "$not":
            if in_field_condition:
                raise ValueError("metadata filter operator $not is only valid as a logical operator")
            if not isinstance(value, dict):
                raise ValueError("metadata filter operator $not expects a dict")
            _validate_metadata_filters(value, depth=depth + 1, in_field_condition=False)
            continue

        if key.startswith("$"):
            if not in_field_condition or key not in _METADATA_FIELD_OPERATORS:
                allowed = sorted(_METADATA_LOGICAL_OPERATORS | _METADATA_FIELD_OPERATORS)
                raise ValueError(f"Unsupported metadata filter operator {key!r}. Allowed operators: {allowed}")
            _validate_metadata_filters(value, depth=depth + 1, in_field_condition=False)
            continue

        if isinstance(value, dict | list):
            _validate_metadata_filters(value, depth=depth + 1, in_field_condition=True)


class ResultSource(Enum):
    """
    Source of a search result - how the document was found.

    Different from SearchType which is the search mode/strategy.
    ResultSource indicates which retrieval method(s) returned this result.
    """

    SEMANTIC = "semantic"  # Found via semantic/vector search
    KEYWORD = "keyword"  # Found via keyword/BM25 search
    BOTH = "both"  # Found in both semantic and keyword results
    FUSED = "fused"  # Result of multi-query RRF fusion
    UNKNOWN = "unknown"  # Fallback when source cannot be determined


@dataclass
class SearchParams:
    """
    Encapsulates all search parameters for KnowledgeBase.search().

    This is the primary search configuration object, providing:
    - Type safety and validation
    - Clean API ergonomics
    - All search features in one place

    Example:
        params = SearchParams(
            query="my question",
            top_k=10,
            search_type=SearchType.HYBRID,
            enable_mmr=True,
        )
        results = await kb.search(params)
    """

    # Core parameters
    query: str = ""  # Required for search execution
    top_k: int = 10  # Number of results to return
    limit: int | None = None  # Deprecated alias for top_k (for backwards compatibility)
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
    enable_mmr: bool = True
    mmr_lambda: float = 0.5
    enable_surrounding_chunks: bool = False
    neighboring_chunks_count: int = 0

    # Filtering
    metadata_filters: dict[str, Any] | None = None
    filters_sql: str | None = None  # Deprecated compatibility field; non-empty values are rejected.

    # Fusion tuning
    alpha: float = 0.5  # semantic/keyword balance (0=keyword, 1=semantic)
    rrf_k: int = 60

    # Reranking
    rerank: bool | None = None
    reranker_model: str | None = None

    # Multi-vector
    title_alpha: float | None = None
    field_alphas: dict[str, float] | None = None

    # Freshness
    freshness_boost: bool | None = None
    freshness_half_life_days: float | None = None

    # Explicitly supplied by multi-KB search after shared query processing.
    precomputed_queries: list[str] | None = None
    precomputed_query_embeddings: dict[str, list[float]] | None = None
    precomputed_primary_query: str | None = None

    def __post_init__(self):
        """Validate and normalize parameters after initialization."""
        # Handle deprecated 'limit' alias -> 'top_k'
        if self.limit is not None:
            self.top_k = self.limit
            self.limit = None  # Clear the alias

        if self.filters_sql:
            if self.filters_sql.strip():
                raise ValueError("filters_sql is no longer supported; use metadata_filters instead")
            self.filters_sql = None

        # Normalize search_type to SearchType enum
        if isinstance(self.search_type, str):
            try:
                self.search_type = SearchType(self.search_type.lower())
            except ValueError:
                valid_types = [t.value for t in SearchType]
                raise ValueError(f"Invalid search_type '{self.search_type}'. Valid types: {valid_types}") from None

        # Auto-enable surrounding chunks if count specified
        if self.neighboring_chunks_count > 0:
            self.enable_surrounding_chunks = True

        # Validate alpha range
        if not (0.0 <= self.alpha <= 1.0):
            raise ValueError("alpha must be between 0.0 and 1.0")

        # Validate rrf_k
        if self.rrf_k <= 0:
            raise ValueError("rrf_k must be positive")

        if self.metadata_filters:
            _validate_metadata_filters(self.metadata_filters)

        if self.precomputed_queries is not None:
            if not isinstance(self.precomputed_queries, list) or not self.precomputed_queries:
                raise ValueError("precomputed_queries must be a non-empty list")
            if any(not isinstance(query, str) or not query for query in self.precomputed_queries):
                raise ValueError("precomputed_queries must contain non-empty strings")
            if self.precomputed_primary_query is not None and (
                not isinstance(self.precomputed_primary_query, str) or not self.precomputed_primary_query
            ):
                raise ValueError("precomputed_primary_query must be a non-empty string")
        elif self.precomputed_query_embeddings is not None:
            raise ValueError("precomputed_query_embeddings requires precomputed_queries")

        if self.precomputed_query_embeddings is not None:
            for query in self.precomputed_queries or []:
                if query not in self.precomputed_query_embeddings:
                    raise ValueError(f"Missing precomputed embedding for query {query!r}")
                embedding = self.precomputed_query_embeddings[query]
                if not isinstance(embedding, list) or not embedding:
                    raise ValueError(f"Precomputed embedding for query {query!r} must be a non-empty list")
                if any(isinstance(value, bool) or not isinstance(value, int | float) for value in embedding):
                    raise ValueError(f"Precomputed embedding for query {query!r} must contain only numbers")

        # Apply YAML config validation (None → uses YAML default)
        config = {
            "similarity_threshold": self.similarity_threshold,
            "top_k": self.top_k,
            "context_window": self.neighboring_chunks_count,
        }
        validated = validate_search_config(config)

        if self.similarity_threshold is None:
            self.similarity_threshold = validated["similarity_threshold"]
        self.top_k = validated["top_k"]
        self.neighboring_chunks_count = validated["context_window"]

    def get_enhanced_filters(self) -> dict[str, Any] | None:
        """Get metadata filters for the search."""
        return self.metadata_filters

    def get_expanded_top_k(self, expansion_factor: int | None = None) -> int:
        """Get top_k with expansion factor for processing."""
        from framework.knowledge.search_config import SearchQuality, get_search_preset

        if expansion_factor is None:
            preset = get_search_preset(SearchQuality.BALANCED)
            expansion_factor = preset.top_k_expansion_factor
        return self.top_k * expansion_factor

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for logging and debugging."""
        query_preview = self.query[:100] + "..." if len(self.query) > 100 else self.query
        return {
            "query": query_preview,
            "top_k": self.top_k,
            "similarity_threshold": self.similarity_threshold,
            "search_type": str(self.search_type.value)
            if isinstance(self.search_type, SearchType)
            else str(self.search_type),
            "enable_query_expansion": self.enable_query_expansion,
            "enable_hyde": self.enable_hyde,
            "enable_surrounding_chunks": self.enable_surrounding_chunks,
            "neighboring_chunks_count": self.neighboring_chunks_count,
            "enable_mmr": self.enable_mmr,
            "has_metadata_filters": bool(self.get_enhanced_filters()),
        }

    def with_query(self, query: str) -> "SearchParams":
        """Return a copy with the query set (for fluent API)."""
        import copy

        params = copy.copy(self)
        params.query = query
        return params


# Backwards compatibility alias
SearchRequest = SearchParams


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


@dataclass
class SearchResult:
    """
    Represents a single search result with metadata.
    """

    document: Document
    score: float
    source_query: str
    source_type: ResultSource | str  # How the result was found
    processing_metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        """Normalize source_type to ResultSource enum."""
        if isinstance(self.source_type, str):
            try:
                self.source_type = ResultSource(self.source_type.lower())
            except ValueError:
                self.source_type = ResultSource.UNKNOWN

    def to_document(self, kb_name: str, enable_surrounding_chunks: bool = False) -> Document:
        """Convert to final Document with enriched metadata."""
        metadata_dict = dict(self.document.metadata) if isinstance(self.document.metadata, dict) else {}

        existing_source = metadata_dict.get("source")
        source_value = self.source_type.value if isinstance(self.source_type, ResultSource) else str(self.source_type)

        # Add search metadata fields directly at top level
        metadata_dict.update(
            {
                "score": float(self.score),
                "knowledge_base": kb_name,
                "source_query": self.source_query,
                "source_type": source_value,
                "neighboring_chunks_applied": enable_surrounding_chunks,
                **self.processing_metadata,
            }
        )

        # Only set "source" if fusion didn't already set it
        if existing_source:
            metadata_dict["source"] = existing_source  # Preserve fusion value
        elif "source" not in metadata_dict:
            metadata_dict["source"] = source_value  # Fallback to search mode

        return Document(id=self.document.id, content=self.document.content, metadata=metadata_dict)


@dataclass
class SearchResponse:
    """
    Complete search response with results and metadata.
    """

    results: list[Document]
    total_found: int
    search_time_ms: float
    query_processing: ProcessedQuery
    query_embedding: list[float] | None = None  # Cached for MMR reuse
    processing_steps: list[str] = field(default_factory=list)
    warning_messages: list[str] = field(default_factory=list)
    debug_info: dict[str, Any] = field(default_factory=dict)

    def add_warning(self, message: str):
        """Add a warning message to the response."""
        self.warning_messages.append(message)

    def add_debug_info(self, key: str, value: Any):
        """Add debug information to the response."""
        self.debug_info[key] = value

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for API responses."""
        return {
            "results": [
                {
                    "id": doc.id,
                    "content": (doc.content[:200] + "..." if len(doc.content) > 200 else doc.content),
                    "score": doc.metadata.get("score"),
                    "source_type": doc.metadata.get("source_type", "unknown"),
                }
                for doc in self.results
            ],
            "total_found": self.total_found,
            "search_time_ms": self.search_time_ms,
            "processing_steps": self.processing_steps,
            "warnings": self.warning_messages,
            "query_info": {
                "original": self.query_processing.original_query,
                "processed": self.query_processing.processed_query,
                "processing_steps": self.query_processing.processing_steps,
            },
        }
