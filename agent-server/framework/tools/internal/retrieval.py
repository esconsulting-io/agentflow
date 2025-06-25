"""
Retrieval capability tool for agents.

Uses @tool decorator and new progress() helper for clean progress tracking.
"""

import uuid
from typing import Optional, List, Dict, Any, AsyncGenerator

from framework import tool, progress

from framework.streaming.enhanced_logger import get_logger

logger = get_logger()


@tool(
    agent="MasterAgent",
    tags=["retrieval", "capability"],
    group="Agent Capabilities",
    icon="circle_stack",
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
    
    # Get agent and validate retrieval is enabled
    from framework.registry import agent_registry
    agent = agent_registry.get(agent_name) if agent_name else None
    
    if not agent or not agent.config.enable_retrieval:
        yield {"error": "Retrieval not enabled for this agent"}
        return
    
    # Phase 1: Knowledge Base Discovery
    for chunk in progress("Discovering available knowledge bases...", container="retrieval", icon="database"):
        yield chunk
    
    # Get knowledge bases for this agent
    if hasattr(agent, 'get_available_knowledge_managers'):
        # Convert managers to BaseKnowledgeBase instances via registry
        from framework.knowledge.registry import KnowledgeBaseRegistry
        available_managers = agent.get_available_knowledge_managers()
        available_kbs = []
        for manager in available_managers:
            kb = KnowledgeBaseRegistry.get(manager.config.name)
            if kb:
                available_kbs.append(kb)
    else:
        # Fallback to global registry
        from framework.knowledge.registry import KnowledgeBaseRegistry
        available_kbs = KnowledgeBaseRegistry.list_all()
    
    if not available_kbs:
        yield {"error": "No knowledge bases configured for this agent", "documents": []}
        return
    
    # Phase 2: Query Processing
    for chunk in progress(f"Processing query for {len(available_kbs)} knowledge bases...", container="retrieval", icon="cog"):
        yield chunk
    
    # Phase 3: Knowledge Base Search
    for chunk in progress("Searching knowledge bases...", container="retrieval", icon="magnifying-glass"):
        yield chunk
    
    all_documents = []
    kb_names_searched = []
    
    for kb in available_kbs:
        try:
            # Search this knowledge base using BaseKnowledgeBase interface
            search_results = await kb.search(query, top_k=top_k)
            if search_results:
                all_documents.extend(search_results)
                kb_names_searched.append(kb.name)
                logger.debug(f"Found {len(search_results)} documents in KB '{kb.name}'")
        except Exception as e:
            logger.warning(f"Error searching KB '{kb.name}': {e}")
            continue
    
    # Phase 4: Result Processing
    for chunk in progress("Processing and ranking results...", container="retrieval", icon="list"):
        yield chunk
    
    # Sort by relevance score if available
    if all_documents and hasattr(all_documents[0], 'score'):
        all_documents.sort(key=lambda doc: getattr(doc, 'score', 0), reverse=True)
    
    # Limit to top_k results
    final_documents = all_documents[:top_k]
    
    # Phase 5: Context Integration
    for chunk in progress("Integrating results with conversation context...", container="retrieval", icon="puzzle-piece"):
        yield chunk
    
    # Prepare rich JSON result instead of formatted string
    if not final_documents:
        result = {
            "documents": [],
            "doc_count": 0,
            "source_count": 0,
            "sources": [],
            "total_found": 0,
            "knowledge_bases_searched": kb_names_searched
        }
    else:
        # Extract document data and sources
        doc_data = []
        sources = set()
        
        for doc in final_documents:
            # Prioritize metadata.source_file over doc.source for better source attribution
            source = doc.metadata.get('source_file') or getattr(doc, 'source', 'unknown')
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
            "total_found": len(all_documents),
            "knowledge_bases_searched": kb_names_searched
        }
    
    # Complete progress
    for chunk in progress(f"Retrieval completed - Found {len(final_documents)} relevant documents", container="retrieval", icon="check-circle"):
        yield chunk
    
    # Return natural result format - ToolExecutor will handle wrapping
    yield result 