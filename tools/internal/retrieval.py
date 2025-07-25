"""
Retrieval capability tool for agents.

Uses @tool decorator for clean tool integration.
"""

import uuid
import time
from typing import Optional, List, Dict, Any, AsyncGenerator, Union

from framework import tool
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import RetrievalResult

logger = get_logger()


async def search_knowledge_bases(
    query: str,
    top_k: int = 5,
    search_type: str = "hybrid",
    similarity_threshold: Optional[float] = None,
    enable_query_rewrite: bool = True,
    enable_query_expansion: bool = False,
    enable_hyde: bool = False,
    enable_surrounding_chunks: bool = False,
    neighboring_chunks_count: int = 0,
    metadata_filters: Optional[Dict[str, Any]] = None,
    kb_filter: Optional[List[str]] = None,  # Optional list of KB IDs to search
    agent_name: Optional[str] = None
) -> Dict[str, Any]:
    """
    Shared search function for knowledge bases.
    
    This function provides the core search logic used by both the retrieval tool
    and the KB search endpoints, ensuring feature parity and consistency.
    
    Args:
        query: Search query string
        top_k: Maximum number of results to return
        search_type: Type of search ("semantic", "keyword", "hybrid")
        similarity_threshold: Minimum similarity score for semantic results
        enable_query_rewrite: Enable LLM-powered query rewriting
        enable_query_expansion: Expand query with related terms
        enable_hyde: Use HyDE technique
        enable_surrounding_chunks: Include neighboring chunks
        neighboring_chunks_count: Number of neighboring chunks
        metadata_filters: Filters for document metadata
        kb_filter: Optional list of KB IDs to limit search to (None = all KBs)
        agent_name: Name of calling agent for context
        
    Returns:
        Dictionary with results in KnowledgeBaseSearchResponse format
    """
    start_time = time.time()
    
    try:
        # Get all available knowledge bases
        all_kbs = KnowledgeBase.list()
        
        # Filter to specific KBs if requested
        if kb_filter:
            available_kbs = [kb for kb in all_kbs if kb.id in kb_filter]
        else:
            available_kbs = all_kbs
        
        if not available_kbs:
            return {
                "results": [],
                "total_results": 0,
                "search_metadata": {
                    "query": query,
                    "search_type": search_type,
                    "top_k": top_k,
                    "similarity_threshold": similarity_threshold,
                    "threshold_applied_to": {
                        "semantic": "all_results",
                        "keyword": "not_applicable", 
                        "hybrid": "semantic_only"
                    }.get(search_type, "all_results"),
                    "explanation": f"No knowledge bases available{' matching filter' if kb_filter else ''}",
                    "advanced_features": {
                        "query_rewrite": enable_query_rewrite,
                        "query_expansion": enable_query_expansion,
                        "hyde": enable_hyde,
                        "surrounding_chunks": enable_surrounding_chunks,
                        "neighboring_chunks_count": neighboring_chunks_count if enable_surrounding_chunks else 0
                    },
                    "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                    "knowledge_bases_searched": []
                }
            }
        
        all_documents = []
        kb_names_searched = []
        
        # Use full top_k for each KB to ensure maximum diversity and quality
        per_kb_limit = top_k
        
        for kb in available_kbs:
            try:
                # Search this knowledge base using BaseKnowledgeBase interface with all advanced features
                search_results = await kb.search(
                    query=query,
                    top_k=per_kb_limit,  # Use per-KB limit for diversity
                    search_type=search_type,
                    similarity_threshold=similarity_threshold,
                    enable_query_rewrite=enable_query_rewrite,
                    enable_query_expansion=enable_query_expansion,
                    enable_hyde=enable_hyde,
                    enable_surrounding_chunks=enable_surrounding_chunks,
                    neighboring_chunks_count=neighboring_chunks_count,
                    metadata_filters=metadata_filters
                )
                if search_results:
                    all_documents.extend(search_results)
                    kb_names_searched.append(kb.name)
                    logger.debug(f"Found {len(search_results)} documents in KB '{kb.name}' using {search_type} search (per-KB limit: {per_kb_limit})")
            except Exception as e:
                logger.warning(f"Error searching KB '{kb.name}' with {search_type} search: {e}")
                continue
        
        # Sort by relevance score if available
        if all_documents and hasattr(all_documents[0], 'metadata') and all_documents[0].metadata.get('score'):
            all_documents.sort(key=lambda doc: doc.metadata.get('score', 0), reverse=True)
        
        # Limit to top_k results (may be more than requested due to per-KB sampling)
        final_documents = all_documents[:top_k]
        
        # Prepare results in KnowledgeBaseSearchResponse format
        if not final_documents:
            return {
                "results": [],
                "total_results": 0,
                "search_metadata": {
                    "query": query,
                    "search_type": search_type,
                    "top_k": top_k,
                    "similarity_threshold": similarity_threshold,
                    "threshold_applied_to": {
                        "semantic": "all_results",
                        "keyword": "not_applicable", 
                        "hybrid": "semantic_only"
                    }.get(search_type, "all_results"),
                    "explanation": f"No relevant documents found using {search_type} search across {len(available_kbs)} knowledge base(s)",
                    "advanced_features": {
                        "query_rewrite": enable_query_rewrite,
                        "query_expansion": enable_query_expansion,
                        "hyde": enable_hyde,
                        "surrounding_chunks": enable_surrounding_chunks,
                        "neighboring_chunks_count": neighboring_chunks_count if enable_surrounding_chunks else 0
                    },
                    "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                    "knowledge_bases_searched": kb_names_searched
                }
            }
        
        # Format results in nested structure
        formatted_results = []
        
        for i, doc in enumerate(final_documents):
            # Extract metadata
            metadata = getattr(doc, 'metadata', {})
            
            # Prioritize metadata.source_file over legacy source field
            source_file = metadata.get('source_file') or metadata.get('source', 'unknown')
            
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
        
        return {
            "results": formatted_results,
            "total_results": len(formatted_results),
            "search_metadata": {
                "query": query,
                "search_type": search_type,
                "top_k": top_k,
                "similarity_threshold": similarity_threshold,
                "threshold_applied_to": {
                    "semantic": "all_results",
                    "keyword": "not_applicable", 
                    "hybrid": "semantic_only"
                }.get(search_type, "all_results"),
                "explanation": f"Results from {len(kb_names_searched)} knowledge base(s) using {search_type} search, ranked by relevance score",
                "advanced_features": {
                    "query_rewrite": enable_query_rewrite,
                    "query_expansion": enable_query_expansion,
                    "hyde": enable_hyde,
                    "surrounding_chunks": enable_surrounding_chunks,
                    "neighboring_chunks_count": neighboring_chunks_count if enable_surrounding_chunks else 0
                },
                "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                "knowledge_bases_searched": kb_names_searched
            }
        }
        
    except Exception as e:
        logger.error(f"Error in shared search function: {e}")
        return {
            "results": [],
            "total_results": 0,
            "search_metadata": {
                "query": query,
                "search_type": search_type,
                "top_k": top_k,
                "similarity_threshold": similarity_threshold,
                "threshold_applied_to": {
                    "semantic": "all_results",
                    "keyword": "not_applicable", 
                    "hybrid": "semantic_only"
                }.get(search_type, "all_results"),
                "explanation": f"Error occurred during {search_type} search: {str(e)}",
                "advanced_features": {
                    "query_rewrite": enable_query_rewrite,
                    "query_expansion": enable_query_expansion,
                    "hyde": enable_hyde,
                    "surrounding_chunks": enable_surrounding_chunks,
                    "neighboring_chunks_count": neighboring_chunks_count if enable_surrounding_chunks else 0
                },
                "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                "knowledge_bases_searched": []
            }
        }


@tool(
    agent="MasterAgent",
    tags=["retrieval", "capability"],
    group="Agent Capabilities",
    icon="circle_stack",
    description="Search configured knowledge bases for relevant information"
)
async def retrieval(
    query: str,
    conversation_history: Optional[List[Dict[str, Any]]] = None,
    agent_name: Optional[str] = None,
    top_k: int = 5,
    search_type: str = "hybrid",  # Default to hybrid for best results
    similarity_threshold: Optional[float] = None,
    enable_query_rewrite: bool = True,  # Enable LLM query enhancement by default
    enable_query_expansion: bool = False,  # Enable query expansion by default  
    enable_hyde: bool = False,  # Enable HyDE by default
    enable_surrounding_chunks: bool = False,  # Keep disabled to avoid overwhelming results
    neighboring_chunks_count: int = 0,
    metadata_filters: Optional[Dict[str, Any]] = None,
    **kwargs  # Framework-injected context
) -> AsyncGenerator[RetrievalResult, None]:
    """
    Search knowledge bases for relevant information using advanced search capabilities.
    
    This tool searches across all configured knowledge bases and returns 
    results in the KnowledgeBaseSearchResponse format for consistency 
    with the Knowledge Base API. Supports all advanced search features.
    
    Args:
        query (str): The search query string to find relevant documents.
            Should be a natural language question or topic.
        conversation_history (Optional[List[Dict[str, Any]]], optional): 
            Previous conversation context for enhanced search relevance.
            Not currently used but available for future enhancements.
            Defaults to None.
        agent_name (Optional[str], optional): 
            Name of the calling agent for context.
            Not currently used but available for future enhancements.
            Defaults to None.
        top_k (int, optional): 
            Maximum number of results to return across all knowledge bases.
            Results are ranked by relevance score. Defaults to 5.
        search_type (str, optional):
            Type of search to perform. Options: "semantic", "keyword", "hybrid".
            "hybrid" combines both semantic and keyword search for best results.
            Defaults to "hybrid".
        similarity_threshold (Optional[float], optional):
            Minimum similarity score for semantic results (0.0 to 1.0).
            Only applies to semantic results in hybrid mode. Defaults to None.
        enable_query_rewrite (bool, optional):
            Enable LLM-powered query rewriting for better search results.
            Defaults to True for enhanced retrieval quality.
        enable_query_expansion (bool, optional): 
            Expand query with related terms for broader search coverage.
            Defaults to True for more comprehensive results.
        enable_hyde (bool, optional): 
            Use HyDE (Hypothetical Document Embeddings) technique for better
            semantic matching. Defaults to True for improved accuracy.
        enable_surrounding_chunks (bool, optional): 
            Include neighboring chunks around each match for more context.
            Defaults to False to keep results focused.
        neighboring_chunks_count (int, optional): 
            Number of neighboring chunks to include around each match.
            Only used when enable_surrounding_chunks=True. Defaults to 0.
        metadata_filters (Optional[Dict[str, Any]], optional):
            Filters for document metadata to narrow search scope.
            Defaults to None for no filtering.
            **kwargs: Framework-injected context parameters.

Returns:
    AsyncGenerator[RetrievalResult, None]: A generator yielding a single
    RetrievalResult with structured knowledge base search results.

    Raises:
        Exception: Any errors during search are caught and returned in the 
            result format with error details in the explanation field.
    """
    
    # Use the shared search function for all knowledge bases
    result = await search_knowledge_bases(
        query=query,
        top_k=top_k,
        search_type=search_type,
        similarity_threshold=similarity_threshold,
        enable_query_rewrite=enable_query_rewrite,
        enable_query_expansion=enable_query_expansion,
        enable_hyde=enable_hyde,
        enable_surrounding_chunks=enable_surrounding_chunks,
        neighboring_chunks_count=neighboring_chunks_count,
        metadata_filters=metadata_filters,
        kb_filter=None,  # Search all KBs
        agent_name=agent_name
    )
    
    # Convert to Pydantic model for structured content type
    yield RetrievalResult(**result) 