"""
Search request and response models for the knowledge base system.

This module provides structured data models to replace the massive parameter
lists and improve type safety for search operations.
"""

from dataclasses import dataclass, field
from typing import Dict, Any, Optional, List, Union, Tuple
from enum import Enum

from framework.knowledge.base import Document
# SearchType defined locally to avoid circular imports
class SearchType(Enum):
    """Supported search types for knowledge base queries."""
    SEMANTIC = "semantic"
    KEYWORD = "keyword" 
    HYBRID = "hybrid"

from framework.knowledge.search_config import validate_search_config


@dataclass
class SearchRequest:
    """
    Encapsulates all search parameters in a structured, validated format.
    
    This replaces the massive parameter list in the original search method,
    providing better type safety, validation, and maintainability.
    """
    
    # Core search parameters
    query: str
    top_k: int = 5
    similarity_threshold: float = 0.5  # Will be overridden by YAML config
    search_type: Union[str, SearchType] = SearchType.SEMANTIC
    
    # Advanced search features
    enable_query_rewrite: Optional[bool] = None
    enable_query_expansion: bool = False
    enable_hyde: bool = False
    enable_surrounding_chunks: bool = False
    neighboring_chunks_count: int = 0  # Will be overridden by YAML config
    
    # Query processing
    enable_query_processors: Optional[bool] = None
    query_processor_config: Optional[Dict[str, Dict[str, Any]]] = None
    
    # Metadata filtering
    metadata_filters: Optional[Dict[str, Any]] = None
    filter_by_document_type: Optional[str] = None
    filter_by_author: Optional[str] = None
    filter_by_date_range: Optional[Tuple[str, str]] = None
    filter_by_language: Optional[str] = None
    filter_by_file_size_range: Optional[Tuple[int, int]] = None
    
    # Fusion parameters
    fusion_alpha: Optional[float] = None  # RRF semantic/keyword weight (0.0-1.0)
    fusion_rrf_k: Optional[int] = None    # RRF k parameter for rank fusion
    fusion_title_alpha: Optional[float] = None  # Title embedding weight
    fusion_field_alphas: Optional[Dict[str, float]] = None  # Field-specific weights

    # Additional parameters
    additional_params: Dict[str, Any] = field(default_factory=dict)
    
    def __post_init__(self):
        """Validate and normalize parameters after initialization."""
        # Auto-enable surrounding chunks if count is specified
        if self.neighboring_chunks_count > 0:
            self.enable_surrounding_chunks = True
        
        # Validate search configuration
        config = {
            "similarity_threshold": self.similarity_threshold,
            "top_k": self.top_k,
            "context_window": self.neighboring_chunks_count
        }
        validated = validate_search_config(config)
        
        self.similarity_threshold = validated["similarity_threshold"]
        self.top_k = validated["top_k"]
        self.neighboring_chunks_count = validated["context_window"]
        
        # Set fusion parameter defaults if not provided
        if self.fusion_alpha is None:
            self.fusion_alpha = 0.5
        if self.fusion_rrf_k is None:
            self.fusion_rrf_k = 60

        # Validate fusion parameters
        if not (0.0 <= self.fusion_alpha <= 1.0):
            raise ValueError("fusion_alpha must be between 0.0 and 1.0")
        if self.fusion_rrf_k <= 0:
            raise ValueError("fusion_rrf_k must be positive")

        # Validate query
        if not self.query or not self.query.strip():
            raise ValueError("Search query cannot be empty")
    
    def get_enhanced_filters(self) -> Optional[Dict[str, Any]]:
        """
        Build enhanced metadata filters from all filter parameters.
        
        Returns:
            Combined metadata filters or None if no filters specified
        """
        enhanced_filters = {}
        
        # Base metadata filters
        if self.metadata_filters:
            enhanced_filters.update(self.metadata_filters)
        
        # Enhanced filtering options
        if self.filter_by_document_type:
            enhanced_filters["document_type"] = self.filter_by_document_type
        if self.filter_by_author:
            enhanced_filters["author"] = self.filter_by_author
        if self.filter_by_language:
            enhanced_filters["language"] = self.filter_by_language
        
        # Range filters
        if self.filter_by_date_range:
            start, end = self.filter_by_date_range
            # Map to created_date and modified_date via boolean OR
            enhanced_filters["$or"] = [
                {"created_date": {"$gte": start, "$lte": end}},
                {"modified_date": {"$gte": start, "$lte": end}},
            ]
        if self.filter_by_file_size_range:
            enhanced_filters["file_size"] = {
                "$gte": self.filter_by_file_size_range[0],
                "$lte": self.filter_by_file_size_range[1]
            }
        
        return enhanced_filters if enhanced_filters else None
    
    def get_expanded_top_k(self, expansion_factor: int = None) -> int:
        """Get top_k with expansion factor for processing."""
        from framework.knowledge.search_config import get_search_preset, SearchQuality
        if expansion_factor is None:
            preset = get_search_preset(SearchQuality.BALANCED)
            expansion_factor = preset.top_k_expansion_factor
        return self.top_k * expansion_factor
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for logging and debugging."""
        return {
            "query": self.query[:100] + "..." if len(self.query) > 100 else self.query,
            "top_k": self.top_k,
            "similarity_threshold": self.similarity_threshold,
            "search_type": str(self.search_type),
            "enable_query_expansion": self.enable_query_expansion,
            "enable_hyde": self.enable_hyde,
            "enable_surrounding_chunks": self.enable_surrounding_chunks,
            "neighboring_chunks_count": self.neighboring_chunks_count,
            "has_metadata_filters": bool(self.get_enhanced_filters()),
            "filter_count": len(self.get_enhanced_filters() or {})
        }


@dataclass
class ProcessedQuery:
    """
    Represents a query after processing (rewriting, expansion, etc.).
    """
    original_query: str
    processed_query: str
    processing_steps: List[str] = field(default_factory=list)
    processing_metadata: Dict[str, Any] = field(default_factory=dict)
    
    def add_processing_step(self, step: str, details: Dict[str, Any] = None):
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
    source_type: str  # 'semantic', 'keyword', 'hybrid', 'both'
    processing_metadata: Dict[str, Any] = field(default_factory=dict)
    
    def to_document(self, kb_name: str, enable_surrounding_chunks: bool = False) -> Document:
        """Convert to final Document with enriched metadata."""
        # Pydantic v2: copy via model_copy to avoid deprecation
        # Create a shallow copy of the pydantic model then update fields via attribute assignment
        base = self.document.metadata.model_copy() if hasattr(self.document.metadata, "model_copy") else self.document.metadata.copy()
        # Ensure we don't mutate the original metadata by creating a new instance
        from .base.document import DocumentMetadata as PydanticDocumentMetadata
        if isinstance(base, PydanticDocumentMetadata):
            metadata = base.model_copy()
            metadata.custom = dict(getattr(metadata, 'custom', {}) or {})
            metadata.custom.update({
                'score': float(self.score),
                'knowledge_base': kb_name,
                'source_query': self.source_query,
                'source_type': self.source_type,
                'neighboring_chunks_applied': enable_surrounding_chunks,
                **self.processing_metadata
            })
        else:
            # Fallback for dict-like metadata
            metadata = base.copy() if hasattr(base, 'copy') else dict(base or {})
            metadata.update({
                'score': float(self.score),
                'knowledge_base': kb_name,
                'source_query': self.source_query,
                'source_type': self.source_type,
                'neighboring_chunks_applied': enable_surrounding_chunks,
                **self.processing_metadata
            })
        
        return Document(
            id=self.document.id,
            content=self.document.content,
            metadata=metadata
        )


@dataclass
class SearchResponse:
    """
    Complete search response with results and metadata.
    """
    results: List[Document]
    total_found: int
    search_time_ms: float
    query_processing: ProcessedQuery
    processing_steps: List[str] = field(default_factory=list)
    warning_messages: List[str] = field(default_factory=list)
    debug_info: Dict[str, Any] = field(default_factory=dict)
    
    def add_warning(self, message: str):
        """Add a warning message to the response."""
        self.warning_messages.append(message)
    
    def add_debug_info(self, key: str, value: Any):
        """Add debug information to the response."""
        self.debug_info[key] = value
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for API responses."""
        return {
            "results": [
                {
                    "id": doc.id,
                    "content": doc.content[:200] + "..." if len(doc.content) > 200 else doc.content,
                    "score": doc.metadata.get("score", 0.0),
                    "source_type": doc.metadata.get("source_type", "unknown")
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
                "processing_steps": self.query_processing.processing_steps
            }
        }


# NOTE: Use SearchQuality from search_config to avoid duplication
from framework.knowledge.search_config import SearchQuality


# ============ PRESET FACTORY FUNCTIONS ============

def create_search_request(query: str, 
                         quality: SearchQuality = SearchQuality.BALANCED,
                         **overrides) -> SearchRequest:
    """
    Create a SearchRequest with predefined quality settings from YAML config.
    
    Args:
        query: Search query string
        quality: Predefined quality level
        **overrides: Override any default settings
        
    Returns:
        Configured SearchRequest
        
    Example:
        >>> request = create_search_request(
        ...     "machine learning", 
        ...     quality=SearchQuality.STRICT,
        ...     top_k=10
        ... )
    """
    from framework.knowledge.search_config import get_search_preset
    
    # Get preset configuration from YAML
    preset = get_search_preset(quality)
    
    # Create request with preset + overrides
    params = {
        "query": query,
        "similarity_threshold": preset.similarity_threshold,
        "enable_surrounding_chunks": preset.context_window > 0,
        "neighboring_chunks_count": preset.context_window,
        **overrides
    }
    
    return SearchRequest(**params)


def create_research_search_request(query: str, **overrides) -> SearchRequest:
    """Create a search request optimized for research with high recall."""
    return create_search_request(
        query,
        quality=SearchQuality.PERMISSIVE,
        enable_query_expansion=True,
        enable_surrounding_chunks=True,
        neighboring_chunks_count=2,
        **overrides
    )


def create_fast_search_request(query: str, **overrides) -> SearchRequest:
    """Create a search request optimized for speed."""
    return create_search_request(
        query,
        quality=SearchQuality.FAST,
        enable_query_expansion=False,
        enable_surrounding_chunks=False,
        **overrides
    )