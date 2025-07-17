"""
Retrieval capability tool for agents.

Uses @tool decorator for clean tool integration.
"""

import uuid
from typing import Optional, List, Dict, Any, AsyncGenerator

from framework import tool
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger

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
    """Search knowledge bases for relevant information."""
    
    try:
        # Get agent for knowledge base access - enhanced resolution for direct LLM calls
        from framework.registry import agent_registry
        
        agent = None
        if agent_name:
            agent = agent_registry.get(agent_name)
        
        # Fallback: Try to get agent from execution context (for direct LLM calls)
        if not agent:
            try:
                context = kwargs.get('context') # Assuming context is passed via kwargs
                if context and context.get('invoking_agent_name'):
                    agent = agent_registry.get(context['invoking_agent_name'])
            except RuntimeError:
                # get_context() failed - we're not in a tool execution context
                pass
        
        # Final fallback: Use MasterAgent as default
        if not agent:
            agent = agent_registry.get('MasterAgent')
        
        # Note: Capability enable/disable settings only affect automatic execution in base_agent.py
        # When tools are called directly by LLM, they should always be available
        if not agent:
            yield {"error": "No agent available for retrieval"}
            return
        
        # Get knowledge bases for this agent
        if hasattr(agent, 'list_knowledge_bases'):
            # Get KB names from agent and convert to instances
            kb_names = agent.list_knowledge_bases()
            available_kbs = []
            for name in kb_names:
                kb = KnowledgeBase.get(name)
                if kb:
                    available_kbs.append(kb)
        else:
            # Fallback to global registry
            available_kbs = KnowledgeBase.list()
        
        if not available_kbs:
            yield {"error": "No knowledge bases configured for this agent", "documents": []}
            return
        
        all_documents = []
        kb_names_searched = []
        
        # Use full top_k for each KB to ensure maximum diversity and quality
        per_kb_limit = top_k
        
        for kb in available_kbs:
            try:
                # Search this knowledge base using BaseKnowledgeBase interface
                search_results = await kb.search(
                    query=query,
                    top_k=per_kb_limit,  # Use per-KB limit for diversity
                    search_type="semantic",
                    similarity_threshold=None,
                    enable_query_expansion=False,
                    enable_hyde=False,
                    enable_surrounding_chunks=False,
                    neighboring_chunks_count=0
                )
                if search_results:
                    all_documents.extend(search_results)
                    kb_names_searched.append(kb.name)
                    logger.debug(f"Found {len(search_results)} documents in KB '{kb.name}' (per-KB limit: {per_kb_limit})")
            except Exception as e:
                logger.warning(f"Error searching KB '{kb.name}': {e}")
                continue
        
        # Sort by relevance score if available
        if all_documents and hasattr(all_documents[0], 'score'):
            all_documents.sort(key=lambda doc: getattr(doc, 'score', 0), reverse=True)
        
        # Limit to top_k results (may be more than requested due to per-KB sampling)
        final_documents = all_documents[:top_k]
        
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
                
                # Extract filename from source path
                filename = source.split('/')[-1] if '/' in source else source
                
                # Determine file type from filename
                extension = ''
                if '.' in filename:
                    extension = '.' + filename.split('.')[-1].lower()
                
                # Map file extensions to display information
                file_type_info = {
                    '.pdf': {'type': '.pdf', 'icon': 'document-text'},
                    '.docx': {'type': '.docx', 'icon': 'document'},
                    '.txt': {'type': '.txt', 'icon': 'document-text'},
                    '.md': {'type': '.md', 'icon': 'document-text'},
                    '.html': {'type': '.html', 'icon': 'globe'},
                    '.htm': {'type': '.html', 'icon': 'globe'},
                }
                
                file_info = file_type_info.get(extension, {'type': extension or 'unknown', 'icon': 'document'})
                
                doc_data.append({
                    "content": doc.content,
                    "source": source,
                    "filename": filename,
                    "file_type": file_info['type'],
                    "score": getattr(doc, 'score', None),
                    "metadata": {
                        "icon": file_info['icon'],
                        "source_type": "knowledge_base",
                        "knowledge_base": kb_names_searched[0] if kb_names_searched else "unknown",
                        "search_type": "semantic",
                        "query_expansion_used": False,
                        "hyde_used": False,
                        "neighboring_chunks_used": False
                    }
                })
            
            result = {
                "documents": doc_data,
                "doc_count": len(final_documents),
                "source_count": len(sources),
                "sources": list(sources),
                "total_found": len(all_documents),
                "knowledge_bases_searched": kb_names_searched
            }
        
        # Return natural result format - ToolExecutor will handle wrapping
        yield result
        
    except GeneratorExit:
        # Handle generator cleanup properly when cancelled/timed out
        logger.debug("Retrieval tool generator was cancelled/closed")
        raise
    except Exception as e:
        # Handle any other unexpected errors
        logger.error(f"Unexpected error in retrieval tool: {e}")
        yield {"error": f"Retrieval tool error: {str(e)}", "documents": []}
    finally:
        # Any cleanup code would go here
        pass 