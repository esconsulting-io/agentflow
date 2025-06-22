"""
BaseKnowledgeBase - Universal Knowledge Base Interface

This module provides the foundational BaseKnowledgeBase class that all knowledge bases
inherit from. It provides standardized access to any vector database implementation
following the same patterns as BaseTool and BaseAgent.

Key Features:
1. Universal Interface: Standardized search methods across all KB implementations
2. Capability Declaration: Clear specification of supported search types and features
3. UI Integration: Rich metadata for frontend display and organization
4. Access Control: Framework for future role-based access control
5. Validation: Early validation of search types and parameters
6. Initialization: Optional async initialization for complex setups

Usage:
    class MyKnowledgeBase(BaseKnowledgeBase):
        def __init__(self):
            super().__init__(
                name="my_kb",
                description="My custom knowledge base",
            )
        
        async def search(self, query: str, **kwargs) -> List[Document]:
            # Implementation specific to your vector DB
            pass
"""

from enum import Enum
from dataclasses import dataclass
from typing import Dict, List, Optional, Any, Union
import asyncio
import logging

logger = logging.getLogger(__name__)

class SearchType(Enum):
    """Supported search types for knowledge base queries."""
    SEMANTIC = "semantic"
    KEYWORD = "keyword" 
    HYBRID = "hybrid"

@dataclass
class Document:
    """Document result from knowledge base search."""
    content: str
    source: str = "unknown"
    score: Optional[float] = None
    metadata: Optional[Dict[str, Any]] = None
    knowledge_base: Optional[str] = None
    id: Optional[str] = None  # Required for reranking functionality

@dataclass
class BaseKnowledgeBase:
    """
    Universal knowledge base interface following BaseTool/BaseAgent pattern.
    Provides standardized access to any vector database implementation.
    
    All search types are universally supported by the framework.
    Individual instances configure their preferred defaults.
    """
    name: str
    description: str
    tags: Optional[List[str]] = None
    source_info: Optional[Dict[str, Any]] = None
    
    # Clean configuration - no "supports_" or "default_" prefixes
    search_type: SearchType = SearchType.SEMANTIC
    top_k: int = 5
    similarity_threshold: float = 0.3
    
    # Advanced query processing features
    enable_query_rewrite: bool = False
    enable_query_expansion: bool = False
    enable_hyde: bool = False
    enable_surrounding_chunks: bool = False
    
    # Access control (optional, for future role-based access)
    access_policies: Optional[Dict[str, Any]] = None
    
    # UI organization (similar to tools)
    group: Optional[str] = "Knowledge Bases"  # Default group for UI organization
    icon: Optional[str] = "circle-stack"      # Default icon for KB display
    icon_variant: Optional[str] = "outline"   # Icon style (outline/solid)
    icon_color: Optional[str] = "blue"        # Icon color for UI
    
    async def initialize(self) -> None:
        """
        Initialize the knowledge base (e.g., load embeddings, connect to DB).
        
        Optional method - implement if KB requires async initialization.
        Default implementation does nothing.
        """
        pass
    
    def validate_search_type(self, search_type: Union[str, SearchType]) -> SearchType:
        """
        Validate and normalize the search type.
        
        Args:
            search_type: The search type to validate (string or enum)
            
        Returns:
            SearchType: Validated search type enum
            
        Raises:
            ValueError: If search type is invalid
        """
        if isinstance(search_type, str):
            try:
                return SearchType(search_type)
            except ValueError:
                valid_types = [t.value for t in SearchType]
                raise ValueError(
                    f"Invalid search type '{search_type}'. Valid types: {valid_types}"
                )
        elif isinstance(search_type, SearchType):
            return search_type
        else:
            raise ValueError(f"Search type must be string or SearchType enum, got {type(search_type)}")
    
    def validate_access(self, user_context: Optional[Dict[str, Any]] = None) -> bool:
        """
        Validate user access to this knowledge base.
        
        Args:
            user_context: User context for access validation
            
        Returns:
            bool: True if access is allowed
            
        Note:
            Default implementation allows all access. Override for custom access control.
        """
        if not self.access_policies:
            return True  # No policies = open access
        
        # Future implementation: role-based access control
        # For now, return True as placeholder
        return True
    
    async def search(
        self,
        query: str,
        top_k: Optional[int] = None,
        similarity_threshold: Optional[float] = None,
        search_type: Optional[Union[str, SearchType]] = None,
        metadata_filters: Optional[Dict] = None,
        user_context: Optional[Dict[str, Any]] = None,
        **kwargs
    ) -> List[Document]:
        """
        Standard search interface - implemented by concrete KB classes.
        
        Args:
            query: Search query string
            top_k: Maximum number of results (uses instance default if None)
            similarity_threshold: Minimum similarity score (uses instance default if None)
            search_type: Type of search (uses instance default if None)
            metadata_filters: Filters for document metadata
            user_context: User context for access control
            **kwargs: Additional search parameters
            
        Returns:
            List of matching documents
            
        Raises:
            ValueError: If search type is invalid
            PermissionError: If user lacks access
        """
        # Validate access
        if not self.validate_access(user_context):
            raise PermissionError(f"Access denied to knowledge base '{self.name}'")
        
        # Use instance defaults if not specified
        search_type = search_type or self.search_type
        top_k = top_k if top_k is not None else self.top_k
        similarity_threshold = similarity_threshold if similarity_threshold is not None else self.similarity_threshold
        
        # Validate and normalize search type
        validated_search_type = self.validate_search_type(search_type)
        
        # Implemented by concrete classes
        raise NotImplementedError
    
    async def search_multiple_queries(
        self,
        queries: List[str],
        **kwargs
    ) -> List[Document]:
        """
        Search with multiple queries, merge and deduplicate results.
        
        Args:
            queries: List of search queries
            **kwargs: Search parameters passed to each search
            
        Returns:
            Merged and deduplicated results from all queries
        """
        all_results = []
        for query in queries:
            # Each search call will validate search_type and access
            results = await self.search(query, **kwargs)
            all_results.extend(results)
        return self._deduplicate_results(all_results)
    
    def _deduplicate_results(self, documents: List[Document]) -> List[Document]:
        """
        Remove duplicate documents based on content similarity.
        
        Args:
            documents: List of documents to deduplicate
            
        Returns:
            Deduplicated list of documents
        """
        if not documents:
            return []
        
        # Simple content-based deduplication for now
        # In the future, this could use semantic similarity
        seen_content = set()
        unique_docs = []
        
        for doc in documents:
            content_hash = hash(doc.content.strip().lower())
            if content_hash not in seen_content:
                seen_content.add(content_hash)
                unique_docs.append(doc)
        
        return unique_docs
    
    def to_dict(self) -> Dict[str, Any]:
        """Serialize KB metadata for LLM discovery and UI display."""
        return {
            "name": self.name,
            "description": self.description,
            "tags": self.tags or [],
            "group": self.group,
            "icon": self.icon,
            "icon_variant": self.icon_variant,
            "icon_color": self.icon_color,
            "capabilities": {
                # All search types are universally supported
                "search_types": ["semantic", "keyword", "hybrid"],
                "query_processing": {
                    "query_rewrite": self.enable_query_rewrite,
                    "query_expansion": self.enable_query_expansion,
                    "hyde": self.enable_hyde,
                    "surrounding_chunks": self.enable_surrounding_chunks
                }
            },
            "defaults": {
                "top_k": self.top_k,
                "similarity_threshold": self.similarity_threshold,
                "search_type": self.search_type.value
            },
            "access_controlled": bool(self.access_policies)
        }
    
    def get_stats(self) -> Dict[str, Any]:
        """
        Get statistics about this knowledge base.
        
        Returns:
            Dict with KB statistics (override in concrete classes)
        """
        return {
            "initialized": True,
            "status": "healthy",
            "kb_type": self.__class__.__name__
        }
    
    def __str__(self) -> str:
        """String representation of the knowledge base."""
        return f"KnowledgeBase(name='{self.name}', default_search='{self.search_type.value}')"
    
    def __repr__(self) -> str:
        """Detailed string representation."""
        return f"BaseKnowledgeBase(name='{self.name}', description='{self.description}', group='{self.group}')" 