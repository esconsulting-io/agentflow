"""
Search request and response models for the knowledge base system.

This module provides structured data models for search operations.
SearchParams is the primary model for configuring KB searches.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from framework.knowledge.base import Document


class SearchType(Enum):
    """Supported search types for knowledge base queries."""

    SEMANTIC = "semantic"
    KEYWORD = "keyword"
    HYBRID = "hybrid"


class ResultSource(Enum):
    """
    Source of a search result - how the document was found.
    
    Different from SearchType which is the search mode/strategy.
    ResultSource indicates which retrieval method(s) returned this result.
    """
    
    SEMANTIC = "semantic"  # Found via semantic/vector search
    KEYWORD = "keyword"    # Found via keyword/BM25 search
    BOTH = "both"          # Found in both semantic and keyword results
    FUSED = "fused"        # Result of multi-query RRF fusion
    UNKNOWN = "unknown"    # Fallback when source cannot be determined


class DocumentSourceType(Enum):
    """
    Type of document source for KB ingestion.
    
    This indicates the format/origin of documents added to a knowledge base.
    """
    
    FILE = "file"          # Generic text file
    PDF = "pdf"            # PDF document
    DOCX = "docx"          # Word document
    POWERPOINT = "powerpoint"  # PowerPoint/PPTX
    EXCEL = "excel"        # Excel/XLSX
    URL = "url"            # Single URL/webpage
    WEBSITE = "website"    # Crawled website (multiple pages)
    CODE = "code"          # Source code files
    MARKDOWN = "markdown"  # Markdown files
    HTML = "html"          # HTML content


from framework.knowledge.search_config import validate_search_config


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
    enable_query_rewrite: bool = False
    enable_query_expansion: bool = False
    enable_hyde: bool = False
    enable_query_processors: bool | None = None
    query_processor_config: dict[str, dict[str, Any]] | None = None
    
    # Result processing
    enable_mmr: bool = True
    mmr_lambda: float = 0.5
    enable_surrounding_chunks: bool = False
    neighboring_chunks_count: int = 0
    
    # Filtering
    metadata_filters: dict[str, Any] | None = None
    filters_sql: str | None = None
    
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
    
    # Additional parameters (for pass-through to lower layers)
    additional_params: dict[str, Any] = field(default_factory=dict)
    
    def __post_init__(self):
        """Validate and normalize parameters after initialization."""
        # Handle deprecated 'limit' alias -> 'top_k'
        if self.limit is not None:
            self.top_k = self.limit
            self.limit = None  # Clear the alias
        
        # Normalize search_type to SearchType enum
        if isinstance(self.search_type, str):
            try:
                self.search_type = SearchType(self.search_type.lower())
            except ValueError:
                valid_types = [t.value for t in SearchType]
                raise ValueError(f"Invalid search_type '{self.search_type}'. Valid types: {valid_types}")
        
        # Auto-enable surrounding chunks if count specified
        if self.neighboring_chunks_count > 0:
            self.enable_surrounding_chunks = True
        
        # Validate alpha range
        if not (0.0 <= self.alpha <= 1.0):
            raise ValueError("alpha must be between 0.0 and 1.0")
        
        # Validate rrf_k
        if self.rrf_k <= 0:
            raise ValueError("rrf_k must be positive")
        
        # Apply YAML config validation
        config = {
            "similarity_threshold": self.similarity_threshold or 0.5,
            "top_k": self.top_k,
            "context_window": self.neighboring_chunks_count,
        }
        validated = validate_search_config(config)
        
        if self.similarity_threshold is None:
            self.similarity_threshold = validated["similarity_threshold"]
        self.top_k = validated["top_k"]
        self.neighboring_chunks_count = validated["context_window"]
        
        # Build additional_params from optional fields
        self._build_additional_params()
    
    def _build_additional_params(self):
        """Build additional_params dict from optional fields."""
        if self.filters_sql is not None:
            self.additional_params["filters_sql"] = self.filters_sql
        if self.rerank is not None:
            self.additional_params["rerank"] = self.rerank
        if self.reranker_model is not None:
            self.additional_params["reranker_model"] = self.reranker_model
        if self.freshness_boost is not None:
            self.additional_params["freshness_boost"] = self.freshness_boost
        if self.freshness_half_life_days is not None:
            self.additional_params["freshness_half_life_days"] = self.freshness_half_life_days
        if self.title_alpha is not None:
            self.additional_params["title_alpha"] = self.title_alpha
        if self.field_alphas is not None:
            self.additional_params["field_alphas"] = self.field_alphas
    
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
            "search_type": str(self.search_type.value) if isinstance(self.search_type, SearchType) else str(self.search_type),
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
        metadata_dict.update({
            "score": float(self.score),
            "knowledge_base": kb_name,
            "source_query": self.source_query,
            "source_type": source_value,
            "neighboring_chunks_applied": enable_surrounding_chunks,
            **self.processing_metadata,
        })
        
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


# Import SearchQuality from search_config
from framework.knowledge.search_config import SearchQuality


# ============ FACTORY FUNCTIONS ============


def create_search_params(
    query: str = "",
    quality: SearchQuality = SearchQuality.BALANCED,
    **overrides,
) -> SearchParams:
    """
    Create SearchParams with predefined quality settings from YAML config.

    Args:
        query: Search query string
        quality: Predefined quality level
        **overrides: Override any default settings

    Returns:
        Configured SearchParams

    Example:
        >>> params = create_search_params("machine learning", quality=SearchQuality.STRICT, top_k=10)
        >>> results = await kb.search(params)
    """
    from framework.knowledge.search_config import get_search_preset

    # Get preset configuration from YAML
    preset = get_search_preset(quality)

    # Create params with preset + overrides
    return SearchParams(
        query=query,
        similarity_threshold=preset.similarity_threshold,
        enable_surrounding_chunks=preset.context_window > 0,
        neighboring_chunks_count=preset.context_window,
        **overrides,
    )


def create_research_params(query: str = "", **overrides) -> SearchParams:
    """Create search params optimized for research with high recall."""
    return create_search_params(
        query=query,
        quality=SearchQuality.PERMISSIVE,
        enable_query_expansion=True,
        enable_surrounding_chunks=True,
        neighboring_chunks_count=2,
        **overrides,
    )


def create_fast_params(query: str = "", **overrides) -> SearchParams:
    """Create search params optimized for speed."""
    return create_search_params(
        query=query,
        quality=SearchQuality.FAST,
        enable_query_expansion=False,
        enable_surrounding_chunks=False,
        **overrides,
    )


# Backwards compatibility aliases for old factory functions
def create_search_request(query: str, quality: SearchQuality = SearchQuality.BALANCED, **overrides) -> SearchParams:
    """Deprecated: Use create_search_params instead."""
    return create_search_params(query=query, quality=quality, **overrides)


def create_research_search_request(query: str, **overrides) -> SearchParams:
    """Deprecated: Use create_research_params instead."""
    return create_research_params(query=query, **overrides)

