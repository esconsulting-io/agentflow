"""
Retrieval capability tool for agents.

Uses @tool decorator and ToolProgress streaming for consistent progress tracking.
"""

import uuid
from typing import Optional, List, Dict, Any, AsyncGenerator

from framework import tool

from framework.streaming.enhanced_logger import get_logger
from framework.streaming.tool_streaming import ToolProgress

logger = get_logger()


@tool(
    agent="MasterAgent",
    tags=["retrieval", "capability"],
    group="Agent Capabilities",
    icon="search",
    description="Search configured knowledge bases for relevant information"
)
async def retrieval(
    query: str,
    conversation_history: Optional[List[Dict]] = None,
    agent_name: Optional[str] = None,
    top_k: int = 5,
    **kwargs  # Framework-injected context
) -> AsyncGenerator[Any, None]:
    """Search knowledge bases for relevant information with detailed progress tracking."""
    
    # Extract framework-injected context parameters
    tool_call_id = kwargs.get('llm_tool_call_id', f"retrieval_{uuid.uuid4().hex[:8]}")
    
    # Get agent and validate retrieval is enabled
    from framework.registry import agent_registry
    agent = agent_registry.get(agent_name) if agent_name else None
    
    if not agent or not agent.config.enable_retrieval:
        yield ToolProgress.fail(
            phase_id="validation",
            message="Retrieval not enabled for this agent",
            execution_context=kwargs
        )
        return
    
    try:
        # Phase 1: Knowledge Base Discovery
        yield ToolProgress.update(
            phase_id="discovery",
            message="Discovering available knowledge bases...",
            execution_context=kwargs,
            icon="database"
        )
        
        # Get knowledge bases for this agent
        from framework.agents.capabilities.knowledge.registry import KnowledgeBaseRegistry
        registry = KnowledgeBaseRegistry()
        
        # Get configured knowledge bases for this agent
        agent_kb_names = agent.config.knowledge_bases if agent.config.knowledge_bases else []
        available_kbs = []
        
        if agent_kb_names:
            for kb_name in agent_kb_names:
                kb = registry.get_knowledge_base(kb_name)
                if kb:
                    available_kbs.append(kb)
        
        if not available_kbs:
            yield ToolProgress.fail(
                phase_id="discovery",
                message="No knowledge bases configured for this agent",
                execution_context=kwargs
            )
            yield {"error": "No knowledge bases configured for this agent", "documents": []}
            return
        
        # Phase 2: Query Processing
        yield ToolProgress.update(
            phase_id="processing",
            message=f"Processing query for {len(available_kbs)} knowledge bases...",
            execution_context=kwargs,
            icon="cog"
        )
        
        # Phase 3: Knowledge Base Search
        yield ToolProgress.update(
            phase_id="search",
            message="Searching knowledge bases...",
            execution_context=kwargs,
            icon="magnifying-glass"
        )
        
        all_documents = []
        kb_names_searched = []
        
        for kb in available_kbs:
            try:
                # Search this knowledge base
                search_results = await kb.search(query, top_k=top_k)
                if search_results:
                    all_documents.extend(search_results)
                    kb_names_searched.append(kb.name)
                    logger.debug(f"Found {len(search_results)} documents in KB '{kb.name}'")
            except Exception as e:
                logger.warning(f"Error searching KB '{kb.name}': {e}")
                continue
        
        # Phase 4: Result Processing
        yield ToolProgress.update(
            phase_id="ranking",
            message="Processing and ranking results...",
            execution_context=kwargs,
            icon="list"
        )
        
        # Sort by relevance score if available
        if all_documents and hasattr(all_documents[0], 'score'):
            all_documents.sort(key=lambda doc: getattr(doc, 'score', 0), reverse=True)
        
        # Limit to top_k results
        final_documents = all_documents[:top_k]
        
        # Phase 5: Context Integration
        yield ToolProgress.update(
            phase_id="integration",
            message="Integrating results with conversation context...",
            execution_context=kwargs,
            icon="puzzle-piece"
        )
        
        # Prepare rich JSON result instead of formatted string
        if not final_documents:
            result = {
                "documents": [],
                "doc_count": 0,
                "source_count": 0,
                "sources": [],
                "total_found": 0
            }
        else:
            # Extract document data and sources
            doc_data = []
            sources = set()
            
            for doc in final_documents:
                source = getattr(doc, 'source', 'unknown')
                sources.add(source)
                doc_data.append({
                    "content": doc.content,
                    "source": source,
                    "score": getattr(doc, 'score', None)
                })
            
            result = {
                "documents": doc_data,
                "doc_count": len(final_documents),
                "source_count": len(sources),
                "sources": list(sources),
                "total_found": len(all_documents)
            }
        
        # Complete progress
        yield ToolProgress.complete(
            phase_id="integration",
            message=f"Retrieval completed - Found {len(final_documents)} relevant documents",
            execution_context=kwargs,
            icon="check-circle"
        )
        
        # Return natural result format - ToolExecutor will handle wrapping
        yield result
        
    except Exception as e:
        logger.error(f"Retrieval tool error: {e}", exc_info=True)
        yield ToolProgress.fail(
            phase_id="error",
            message=f"Retrieval failed: {str(e)}",
            execution_context=kwargs,
            error=str(e)
        )
        # Let the exception bubble up for ToolExecutor to handle
        raise 