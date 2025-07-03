"""
Knowledge Base Discovery Tool

This tool allows agents to discover and explore available knowledge bases with detailed metadata.
It provides information about capabilities, search types, and configuration options.

This tool complements the retrieve tool by providing discovery functionality,
keeping retrieval focused on search while this tool handles KB exploration.
"""

from typing import AsyncGenerator, Any, Optional, List, Dict
import logging

from framework.tools.decorators import tool
from framework.streaming.progress import progress

logger = logging.getLogger(__name__)

@tool(
    agent="MasterAgent",
    tags=["knowledge", "discovery"],
    group="Knowledge & Research", 
    icon="database",
)
async def get_knowledge_bases(
    agent_name: Optional[str] = None,
    tags: Optional[List[str]] = None,
    include_capabilities: bool = True,
    include_stats: bool = False,
    **kwargs
) -> AsyncGenerator[Any, None]:
    """
    Discover available knowledge bases with detailed metadata.
    
    Args:
        agent_name: Get KBs available to specific agent (default: current agent)
        tags: Filter by knowledge base tags
        include_capabilities: Include capability details (search types, features)
        include_stats: Include usage statistics and health info
    """
    
    yield progress("Discovering knowledge bases...", icon="database")
    
    # Import here to avoid circular dependency
    from framework.registry import agent_registry
    from framework.knowledge.registry import KnowledgeBaseRegistry
    
    # Get agent context
    agent = agent_registry.get(agent_name) if agent_name else None
    
    # Get knowledge base information
    if agent and hasattr(agent, 'list_knowledge_bases'):
        # Use agent's knowledge base list if available
        kb_names = agent.list_knowledge_bases()
    else:
        # Fallback to global registry
        managers = KnowledgeBaseRegistry.all_managers()
        kb_names = [manager.config.name for manager in managers]
    
    # Build result with knowledge base metadata
    knowledge_bases = []
    for kb_name in kb_names:
        manager = KnowledgeBaseRegistry.get_manager(kb_name)
        if manager:
            kb_info = {
                "name": manager.config.name,
                "description": f"Knowledge base for {manager.config.name}",
                "source_type": manager.config.source_type,
                "search_type": manager.config.search_type,
                "top_k": manager.config.top_k,
                "similarity_threshold": manager.config.similarity_threshold,
                "chunk_size": manager.config.chunk_size,
                "chunk_overlap": manager.config.chunk_overlap,
                "group": "Knowledge Bases",
                "tags": ["knowledge", "search", manager.config.search_type],
                "icon": "circle-stack"
            }
            
            if include_capabilities:
                kb_info["capabilities"] = {
                    "search_types": ["semantic", "keyword", "hybrid"],
                    "reranker_enabled": bool(manager.config.reranker_config and manager.config.reranker_config.enabled),
                    "query_rewriter_enabled": bool(manager.config.query_rewriter_config and manager.config.query_rewriter_config.enabled)
                }
            
            knowledge_bases.append(kb_info)
    
    result = {
        "knowledge_bases": knowledge_bases,
        "total_count": len(knowledge_bases),
        "scope": f"agent '{agent_name}'" if agent_name else "global registry",
        "available_search_types": ["semantic", "keyword", "hybrid"]
    }
    
    yield progress(f"Found {len(knowledge_bases)} knowledge bases", icon="check")
    yield progress("Knowledge base discovery completed", icon="check-circle")
    yield result 