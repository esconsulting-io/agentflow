"""
Knowledge Base Registry - Global registry for all knowledge bases.

This module provides centralized management of knowledge bases with support for:
1. Global registration and discovery
2. UI integration with metadata
3. Parallel search across multiple KBs
4. Thread-safe operations
5. Automatic initialization
"""

from typing import Dict, List, Optional, Any, Union
import asyncio
import logging
from datetime import datetime, timezone

from .base_knowledge_base import BaseKnowledgeBase, Document

logger = logging.getLogger(__name__)

class KnowledgeBaseRegistry:
    """
    Global registry for all knowledge bases.
    Supports automatic discovery, metadata querying, and intelligent routing.
    """
    _knowledge_bases: Dict[str, BaseKnowledgeBase] = {}
    _initialized: bool = False
    _lock: Optional[asyncio.Lock] = None
    
    @classmethod
    async def register(
        cls, 
        knowledge_base: BaseKnowledgeBase,
        auto_initialize: bool = True
    ) -> None:
        """Register a knowledge base in the global registry."""
        # Initialize lock if needed
        if cls._lock is None:
            cls._lock = asyncio.Lock()
        
        async with cls._lock:
            if knowledge_base.name in cls._knowledge_bases:
                logger.warning(f"Knowledge base '{knowledge_base.name}' already registered, overwriting")
            
            cls._knowledge_bases[knowledge_base.name] = knowledge_base
            
            if auto_initialize and hasattr(knowledge_base, 'initialize'):
                try:
                    await knowledge_base.initialize()
                    logger.debug(f"Initialized knowledge base: {knowledge_base.name}")
                except Exception as e:
                    logger.warning(f"Failed to initialize knowledge base '{knowledge_base.name}': {e}")
            
            logger.info(f"Registered knowledge base: {knowledge_base.name}")
    
    @classmethod
    def get(cls, name: str) -> Optional[BaseKnowledgeBase]:
        """Get a specific knowledge base by name."""
        return cls._knowledge_bases.get(name)
    
    @classmethod
    def list_all(cls) -> List[BaseKnowledgeBase]:
        """Get all registered knowledge bases."""
        return list(cls._knowledge_bases.values())
    
    @classmethod
    def list_by_tags(cls, tags: List[str]) -> List[BaseKnowledgeBase]:
        """Get knowledge bases matching any of the provided tags."""
        matching_kbs = []
        for kb in cls._knowledge_bases.values():
            if kb.tags and any(tag in kb.tags for tag in tags):
                matching_kbs.append(kb)
        return matching_kbs
    
    @classmethod
    def get_metadata(cls) -> Dict[str, Dict[str, Any]]:
        """Get metadata for all registered knowledge bases (for LLM discovery and UI)."""
        return {
            name: kb.to_dict() 
            for name, kb in cls._knowledge_bases.items()
        }
    
    @classmethod
    def list_for_ui(cls) -> List[Dict[str, Any]]:
        """Get knowledge bases formatted for UI display (similar to tools list)."""
        kb_list = []
        for kb in cls._knowledge_bases.values():
            kb_info = {
                "name": kb.name,
                "description": kb.description,
                "tags": kb.tags or [],
                "group": kb.group or "Knowledge Bases",
                "icon": kb.icon or "circle-stack",
                "icon_variant": kb.icon_variant or "outline",
                "icon_color": kb.icon_color or "blue",
                "type": "knowledge_base",  # Distinguish from tools
                "capabilities": {
                    "search_types": ["semantic", "keyword", "hybrid"],  # All types universally supported
                    "query_processing": {
                        "query_rewrite": kb.enable_query_rewrite,
                        "query_expansion": kb.enable_query_expansion,
                        "hyde": kb.enable_hyde,
                        "surrounding_chunks": kb.enable_surrounding_chunks
                    },
                    "default_search_type": kb.search_type.value
                }
            }
            kb_list.append(kb_info)
        
        # Sort by group, then by name
        kb_list.sort(key=lambda x: (x["group"], x["name"]))
        return kb_list
    
    @classmethod
    async def search_all(
        cls,
        query: str,
        exclude_kbs: Optional[List[str]] = None,
        **search_kwargs
    ) -> Dict[str, List[Document]]:
        """Search all registered knowledge bases and return results by KB name."""
        exclude_kbs = exclude_kbs or []
        results = {}
        
        search_tasks = []
        kb_names = []
        
        for name, kb in cls._knowledge_bases.items():
            if name not in exclude_kbs:
                search_tasks.append(kb.search(query, **search_kwargs))
                kb_names.append(name)
        
        if search_tasks:
            search_results = await asyncio.gather(*search_tasks, return_exceptions=True)
            
            for name, result in zip(kb_names, search_results):
                if isinstance(result, Exception):
                    logger.warning(f"Search failed for KB '{name}': {result}")
                    results[name] = []
                else:
                    results[name] = result
        
        return results
    
    @classmethod
    async def initialize(cls, kb_configs: List) -> None:
        """
        Initialize knowledge bases from configuration objects.
        
        Args:
            kb_configs: List of KnowledgeConfig objects
        """
        if cls._initialized:
            logger.info("Knowledge base registry already initialized, skipping")
            return
        
        if not kb_configs:
            logger.info("No knowledge base configurations provided")
            cls._initialized = True
            return
        
        logger.info(f"Initializing {len(kb_configs)} knowledge bases...")
        
        # Initialize lock if needed
        if cls._lock is None:
            cls._lock = asyncio.Lock()
        
        async with cls._lock:
            for kb_config in kb_configs:
                try:
                    # Import here to avoid circular imports
                    from ..agents.capabilities.knowledge.manager import KnowledgeManager
                    from .base_knowledge_base import BaseKnowledgeBase, SearchType
                    
                    # Extract config values with defaults
                    config_dict = kb_config.model_dump() if hasattr(kb_config, 'model_dump') else kb_config
                    
                    # Create knowledge manager for the actual processing - it expects a KnowledgeConfig object
                    knowledge_manager = KnowledgeManager(config=kb_config)
                    
                    # Initialize the knowledge manager
                    await knowledge_manager.build_or_load()
                    
                    # Create a wrapper BaseKnowledgeBase that uses the knowledge manager
                    class ConfiguredKnowledgeBase(BaseKnowledgeBase):
                        def __init__(self, manager: KnowledgeManager, config: dict):
                            # Convert string search type to enum
                            search_type_str = config.get('search_type', 'semantic')
                            if search_type_str == 'bm25':
                                search_type_str = 'keyword'  # Map legacy bm25 to keyword
                            
                            try:
                                search_type_enum = SearchType(search_type_str)
                            except ValueError:
                                logger.warning(f"Invalid search type '{search_type_str}', defaulting to semantic")
                                search_type_enum = SearchType.SEMANTIC
                            
                            super().__init__(
                                name=config['name'],
                                description=f"Knowledge base for {config['name']}",
                                search_type=search_type_enum,
                                top_k=config.get('top_k', 10),
                                similarity_threshold=config.get('similarity_threshold', 0.3),
                                group=config.get('group', 'Default'),
                                tags=config.get('tags', [])
                            )
                            self.manager = manager
                            self._vector_db = manager.vector_db  # Store reference for content browsing
                            # Store source info for file listing
                            self.source_info = {
                                'source_paths': config.get('source_paths', []),
                                'source_type': config.get('source_type', 'file'),
                                'last_updated': datetime.now(timezone.utc).isoformat()
                            }
                        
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
                            """Search using the knowledge manager."""
                            # Validate access
                            if not self.validate_access(user_context):
                                raise PermissionError(f"Access denied to knowledge base '{self.name}'")
                            
                            # Use instance defaults if not specified
                            search_type = search_type or self.search_type
                            top_k = top_k if top_k is not None else self.top_k
                            similarity_threshold = similarity_threshold if similarity_threshold is not None else self.similarity_threshold
                            
                            # Validate and normalize search type
                            validated_search_type = self.validate_search_type(search_type)
                            
                            # Use the manager's vector_db directly for better control
                            if hasattr(self.manager, 'vector_db') and hasattr(self.manager.vector_db, 'search'):
                                # Handle different search types
                                if validated_search_type.value == "keyword":
                                    # For keyword search, use hybrid with BM25 only
                                    query_embedding = await self.manager.embedder.embed_query(query)
                                    # Force hybrid search but we'll rely on BM25 results
                                    results = await self.manager.vector_db.search(
                                        query_embedding=query_embedding,
                                        top_k=top_k,
                                        threshold=0.0,  # Lower threshold for keyword search
                                        query=query,
                                        search_type="hybrid"
                                    )
                                else:
                                    # Get query embedding for semantic/hybrid search
                                    query_embedding = await self.manager.embedder.embed_query(query)
                                    
                                    # Call vector DB search directly
                                    results = await self.manager.vector_db.search(
                                        query_embedding=query_embedding,
                                        top_k=top_k,
                                        threshold=similarity_threshold,
                                        query=query,
                                        search_type=validated_search_type.value
                                    )
                                
                                # Convert results to new Document format
                                documents = []
                                for i, result in enumerate(results):
                                    if isinstance(result, tuple) and len(result) == 2:
                                        # Result is (document, score) tuple
                                        old_doc, score = result
                                        # Create new Document with score
                                        new_doc = Document(
                                            content=old_doc.content,
                                            source=getattr(old_doc, 'source', 'unknown'),
                                            score=float(score),
                                            metadata=getattr(old_doc, 'metadata', {}),
                                            knowledge_base=self.name,
                                            id=getattr(old_doc, 'id', f"doc_{i}")
                                        )
                                        documents.append(new_doc)
                                    elif hasattr(result, 'content'):
                                        # Convert legacy Document to new Document
                                        existing_score = getattr(result, 'score', None) if hasattr(result, 'score') else 0.0
                                        new_doc = Document(
                                            content=result.content,
                                            source=getattr(result, 'source', 'unknown'),
                                            score=existing_score or 0.0,
                                            metadata=getattr(result, 'metadata', {}),
                                            knowledge_base=self.name,
                                            id=getattr(result, 'id', f"doc_{i}")
                                        )
                                        documents.append(new_doc)
                                    else:
                                        # Unknown result format, skip with warning
                                        logger.warning(f"Unknown search result format: {type(result)}")
                                        continue
                                
                                return documents[:top_k]
                            
                            else:
                                # Fallback to manager search if vector_db not accessible
                                logger.warning(f"Vector DB not accessible, falling back to manager search")
                                results = await self.manager.search(
                                    query=query,
                                    top_k=top_k
                                )
                                return results
                    
                    # Create and register the knowledge base
                    kb = ConfiguredKnowledgeBase(knowledge_manager, config_dict)
                    cls._knowledge_bases[kb.name] = kb
                    
                    logger.info(f"Initialized knowledge base: {kb.name}")
                    
                except Exception as e:
                    logger.error(f"Failed to initialize knowledge base '{config_dict.get('name', 'unknown')}': {e}", exc_info=True)
                    # Continue with other KBs even if one fails
        
        cls._initialized = True
        logger.info(f"Knowledge base registry initialization complete. {len(cls._knowledge_bases)} KBs available.")
    
    @classmethod
    def all_managers(cls) -> List:
        """Get all knowledge managers for cleanup purposes."""
        managers = []
        for kb in cls._knowledge_bases.values():
            if hasattr(kb, 'manager'):
                managers.append(kb.manager)
        return managers
    
    @classmethod  
    def clear(cls) -> None:
        """Clear all registered knowledge bases (primarily for testing)."""
        cls._knowledge_bases.clear()
        cls._initialized = False
        logger.info("Cleared all knowledge bases from registry")
    
    @classmethod
    def count(cls) -> int:
        """Get the number of registered knowledge bases."""
        return len(cls._knowledge_bases)
    
    @classmethod
    def is_registered(cls, name: str) -> bool:
        """Check if a knowledge base is registered."""
        return name in cls._knowledge_bases
    
    @classmethod
    def get_names(cls) -> List[str]:
        """Get list of all registered knowledge base names."""
        return list(cls._knowledge_bases.keys())
    
    @classmethod
    def list(
        cls,
        agent_name: Optional[str] = None,
        registered_kb_names: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        include_capabilities: bool = True,
        include_stats: bool = False,
        format: str = "detailed"
    ) -> Union[List[str], Dict[str, Any]]:
        """
        List knowledge bases with optional filtering and formatting.
        
        Args:
            agent_name: Name of the agent (for scope info)
            registered_kb_names: Specific KBs registered to agent (if None, uses all global KBs)
            tags: Filter by knowledge base tags
            include_capabilities: Include capability details (search types, features)
            include_stats: Include usage statistics and health info
            format: Return format - "names", "detailed", or "ui"
            
        Returns:
            List of KB names or detailed metadata dict
        """
        # Determine which KBs to include
        if registered_kb_names:
            # Agent has specific KBs registered
            available_kbs = [
                cls._knowledge_bases[name] 
                for name in registered_kb_names 
                if name in cls._knowledge_bases
            ]
            scope = f"agent '{agent_name}'" if agent_name else "specific agent"
        else:
            # Agent uses all global KBs
            available_kbs = list(cls._knowledge_bases.values())
            scope = "global registry"
        
        # Apply tag filtering if specified
        if tags:
            available_kbs = [
                kb for kb in available_kbs
                if kb.tags and any(tag in kb.tags for tag in tags)
            ]
        
        # Return format handling
        if format == "names":
            return [kb.name for kb in available_kbs]
        elif format == "ui":
            return cls._format_for_ui(available_kbs)
        else:  # format == "detailed"
            return cls._format_detailed(available_kbs, scope, tags, include_capabilities, include_stats)
    
    @classmethod
    def _format_for_ui(cls, kbs: List[BaseKnowledgeBase]) -> List[Dict[str, Any]]:
        """Format KBs for UI display."""
        kb_list = []
        for kb in kbs:
            kb_info = {
                "name": kb.name,
                "description": kb.description,
                "tags": kb.tags or [],
                "group": kb.group or "Knowledge Bases",
                "icon": kb.icon or "circle-stack",
                "icon_variant": kb.icon_variant or "outline",
                "icon_color": kb.icon_color or "blue",
                "type": "knowledge_base",
                "capabilities": {
                    "search_types": ["semantic", "keyword", "hybrid"],
                    "query_processing": {
                        "query_rewrite": kb.enable_query_rewrite,
                        "query_expansion": kb.enable_query_expansion,
                        "hyde": kb.enable_hyde,
                        "surrounding_chunks": kb.enable_surrounding_chunks
                    },
                    "default_search_type": kb.search_type.value
                }
            }
            kb_list.append(kb_info)
        
        kb_list.sort(key=lambda x: (x["group"], x["name"]))
        return kb_list
    
    @classmethod
    def _format_detailed(
        cls, 
        kbs: List[BaseKnowledgeBase], 
        scope: str, 
        tags: Optional[List[str]], 
        include_capabilities: bool, 
        include_stats: bool
    ) -> Dict[str, Any]:
        """Format KBs with detailed metadata."""
        kb_details = {}
        
        for kb in kbs:
            kb_info = {
                "name": kb.name,
                "description": kb.description,
                "tags": kb.tags or []
            }
            
            if include_capabilities:
                kb_info["capabilities"] = {
                    "search_types": ["semantic", "keyword", "hybrid"],
                    "query_processing": {
                        "query_rewrite": kb.enable_query_rewrite,
                        "query_expansion": kb.enable_query_expansion,
                        "hyde": kb.enable_hyde,
                        "surrounding_chunks": kb.enable_surrounding_chunks
                    }
                }
                kb_info["defaults"] = {
                    "top_k": kb.top_k,
                    "similarity_threshold": kb.similarity_threshold,
                    "search_type": kb.search_type.value
                }
            
            if include_stats:
                # Note: stats collection would need async handling in the calling code
                kb_info["stats"] = kb.get_stats() if hasattr(kb, 'get_stats') and callable(getattr(kb, 'get_stats')) else {}
            
            kb_details[kb.name] = kb_info
        
        return {
            "knowledge_bases": kb_details,
            "total_count": len(kbs),
            "scope": scope,
            "filtered_by_tags": tags or []
        } 