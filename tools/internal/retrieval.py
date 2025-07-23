"""
Retrieval capability tool for agents.

Uses @tool decorator for clean tool integration.
"""

import uuid
import time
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
    
    start_time = time.time()
    
    try:
        # This tool is registered with MasterAgent and has access to all knowledge bases
        # No need to look up agents - just use the global knowledge base registry
        available_kbs = KnowledgeBase.list()
        
        if not available_kbs:
            yield {
                "results": [],
                "total_results": 0,
                "search_metadata": {
                    "query": query,
                    "search_type": "semantic",
                    "top_k": top_k,
                    "similarity_threshold": None,
                    "threshold_applied_to": "all_results",
                    "explanation": "No knowledge bases configured for this agent",
                    "processing_time_ms": round((time.time() - start_time) * 1000, 2)
                }
            }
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
        if all_documents and hasattr(all_documents[0], 'metadata') and all_documents[0].metadata.get('score'):
            all_documents.sort(key=lambda doc: doc.metadata.get('score', 0), reverse=True)
        
        # Limit to top_k results (may be more than requested due to per-KB sampling)
        final_documents = all_documents[:top_k]
        
        # Prepare results in KnowledgeBaseSearchResponse format
        if not final_documents:
            result = {
                "results": [],
                "total_results": 0,
                "search_metadata": {
                    "query": query,
                    "search_type": "semantic",
                    "top_k": top_k,
                    "similarity_threshold": None,
                    "threshold_applied_to": "all_results",
                    "explanation": "No relevant documents found in knowledge bases",
                    "processing_time_ms": round((time.time() - start_time) * 1000, 2)
                }
            }
        else:
            # Format results in nested structure
            formatted_results = []
            
            for i, doc in enumerate(final_documents):
                # Extract metadata
                metadata = getattr(doc, 'metadata', {})
                
                # Prioritize metadata.source_file over legacy source field
                source_file = metadata.get('source_file') or metadata.get('source', 'unknown')
                
                # Extract filename from source path
                filename = source_file.split('/')[-1] if '/' in source_file else source_file
                
                # Get actual score from metadata (real scores instead of null)
                score = metadata.get('score', 0.0)
                
                # Calculate chunk metrics
                content = doc.content
                word_count = len(content.split())
                char_count = len(content)
                chunk_index = metadata.get('chunk_number', metadata.get('chunk_index', i))
                
                # Create chunk object with rich metadata
                chunk = {
                    "id": getattr(doc, 'id', f"doc_{i}"),
                    "content": content,
                    "metadata": metadata,
                    "source_file": source_file,
                    "chunk_index": chunk_index,
                    "char_count": char_count,
                    "word_count": word_count
                }
                
                # Create result with nested structure
                formatted_results.append({
                    "chunk": chunk,
                    "score": score
                })
            
            # Sort by score (highest first)
            formatted_results.sort(key=lambda x: x["score"], reverse=True)
            
            result = {
                "results": formatted_results,
                "total_results": len(formatted_results),
                "search_metadata": {
                    "query": query,
                    "search_type": "semantic",
                    "top_k": top_k,
                    "similarity_threshold": None,
                    "threshold_applied_to": "all_results",
                    "explanation": f"Results from {len(kb_names_searched)} knowledge base(s), ranked by similarity score",
                    "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                    "knowledge_bases_searched": kb_names_searched
                }
            }
        
        # Return new format
        yield result
        
    except GeneratorExit:
        # Handle generator cleanup properly when cancelled/timed out
        logger.debug("Retrieval tool generator was cancelled/closed")
        raise
    except Exception as e:
        # Handle any other unexpected errors
        logger.error(f"Unexpected error in retrieval tool: {e}")
        yield {
            "results": [],
            "total_results": 0,
            "search_metadata": {
                "query": query,
                "search_type": "semantic",
                "top_k": top_k,
                "similarity_threshold": None,
                "threshold_applied_to": "all_results",
                "explanation": f"Error occurred during search: {str(e)}",
                "processing_time_ms": round((time.time() - start_time) * 1000, 2)
            }
        }
    finally:
        # Any cleanup code would go here
        pass 