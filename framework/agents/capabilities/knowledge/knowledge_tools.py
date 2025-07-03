"""
Knowledge search capability tool for agents.

Uses @tool decorator and new progress() helper for clean progress tracking.
"""
from typing import Optional, List, Dict, Any, AsyncGenerator, Union
import uuid

from framework import tool, progress
from framework.models.enums import ChunkStatus, VisualTreatment
from framework.knowledge.base_knowledge_base import Document
from framework.knowledge.registry import KnowledgeBaseRegistry


@tool(
    agent="MasterAgent",
    tags=["knowledge", "search"],
    group="Knowledge & Research",
    icon="circle_stack",
    description="Search configured knowledge bases for relevant information"
)
async def knowledge_search(
    query: str,
    top_k: int = 5,
    agent_name: Optional[str] = None,
    **kwargs  # Framework-injected context
) -> AsyncGenerator[Any, None]:
    """
    Search configured knowledge bases for relevant information.
    
    Args:
        query: Search query string
        top_k: Maximum number of results to return
        agent_name: Name of the agent (for knowledge base filtering)
        
    Yields:
        Progress chunks and final results
    """
    # Get tool_call_id from framework context
    tool_call_id = kwargs.get('llm_tool_call_id', f"knowledge_search_{uuid.uuid4().hex[:8]}")
    
    try:
        # Phase 1: Knowledge Base Discovery
        for chunk in progress("Discovering available knowledge bases...", icon="database"):
            yield chunk
        
        # Get all knowledge managers
        managers = KnowledgeBaseRegistry.all_managers()
        if not managers:
            yield {"documents": [], "total_found": 0, "knowledge_bases_searched": []}
            return
        
        # Phase 2: Multi-KB Search
        for chunk in progress(f"Searching {len(managers)} knowledge base(s)...", icon="magnifying-glass"):
            yield chunk
        
        # Search all knowledge bases
        all_documents = []
        kb_names_searched = []
        
        for manager in managers:
            try:
                # Search this knowledge base (now returns documents directly)
                documents = await manager.search(query, top_k=top_k)
                if documents:
                    all_documents.extend(documents)
                    kb_names_searched.append(manager.config.name)
            except Exception as e:
                # Continue with other managers if one fails
                continue
        
        # Phase 3: Result Processing
        for chunk in progress("Processing and ranking results...", icon="list"):
            yield chunk
        
        # Sort by relevance and limit results
        all_documents.sort(key=lambda doc: getattr(doc, 'score', 0), reverse=True)
        final_results = all_documents[:top_k]
        
        # Convert documents to dictionaries for JSON serialization
        document_dicts = []
        for doc in final_results:
            doc_dict = {
                "content": doc.content,
                "metadata": doc.metadata,
                "source": getattr(doc, 'source', 'unknown')
            }
            if hasattr(doc, 'score'):
                doc_dict["score"] = doc.score
            document_dicts.append(doc_dict)
        
        result = {
            "documents": document_dicts,
            "total_found": len(all_documents),
            "returned_count": len(final_results),
            "knowledge_bases_searched": kb_names_searched
        }
        
        # Phase 4: Search Complete
        for chunk in progress(f"Found {len(final_results)} relevant documents from {len(kb_names_searched)} knowledge base(s)", 
                      icon="check-circle",
                      metadata={
                          "documents_found": len(final_results),
                          "total_found": len(all_documents),
                          "kb_count": len(kb_names_searched)
                      }):
            yield chunk
        
        yield result
        
    except Exception as e:
        # Error in search
        yield {"documents": [], "total_found": 0, "knowledge_bases_searched": [], "error": str(e)}

def register_global_knowledge_search_tool():
    """
    Register the global knowledge search tool.
    
    This function is called by main.py during server startup to ensure
    the knowledge_search tool is available to all agents.
    """
    # The tool is already registered via the @tool decorator
    # This function exists to satisfy the main.py import expectation
    pass 