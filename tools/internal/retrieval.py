"""
Retrieval capability tool for agents.

Uses @tool decorator for clean tool integration.
"""

import uuid
import time
from typing import Optional, List, Dict, Any, AsyncGenerator, Union, Literal

from framework import tool
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import RetrievalResult
import pandas as pd

logger = get_logger()


async def search_knowledge_bases(
    query: str,
    top_k: int = 5,
    search_type: Literal["semantic", "keyword", "hybrid"] = "hybrid",
    similarity_threshold: Optional[float] = None,
    enable_query_rewrite: bool = True,
    enable_query_expansion: bool = False,
    enable_hyde: bool = False,
    enable_surrounding_chunks: bool = False,
    neighboring_chunks_count: int = 0,
    metadata_filters: Optional[Dict[str, Any]] = None,
    kb_filter: Optional[List[str]] = None,  # Optional list of KB IDs to search
    agent_name: Optional[str] = None,
    filters_sql: Optional[str] = None,
    rerank: Optional[bool] = None,
    reranker_model: Optional[str] = None,
    # Fusion and scoring knobs
    alpha: Optional[float] = None,
    rrf_k: Optional[int] = None,
    freshness_boost: Optional[bool] = None,
    freshness_half_life_days: Optional[float] = None,
    # Multi-vector blending
    title_alpha: Optional[float] = None,
    field_alphas: Optional[Dict[str, float]] = None,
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
                    metadata_filters=metadata_filters,
                    filters_sql=filters_sql,
                    rerank=rerank,
                    reranker_model=reranker_model,
                    # Fusion and freshness
                    alpha=alpha,
                    rrf_k=rrf_k,
                    freshness_boost=freshness_boost,
                    freshness_half_life_days=freshness_half_life_days,
                    # Multi-vector blending
                    title_alpha=title_alpha,
                    field_alphas=field_alphas,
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
    description="Search knowledge bases for relevant information. Use kb_ids to search specific knowledge bases by UUID, or leave empty to search all."
)
async def retrieval(
    query: str,
    kb_ids: Optional[List[str]] = None,  # NEW: Knowledge base UUIDs to search (None = all KBs)
    conversation_history: Optional[List[Dict[str, Any]]] = None,
    agent_name: Optional[str] = None,
    top_k: int = 5,
    search_type: Literal["semantic", "keyword", "hybrid"] = "hybrid",  # Default to hybrid
    similarity_threshold: Optional[float] = None,
    enable_query_rewrite: bool = True,  # Enable LLM query enhancement by default
    enable_query_expansion: bool = False,  # Enable query expansion by default  
    enable_hyde: bool = False,  # Enable HyDE by default
    enable_surrounding_chunks: bool = False,  # Keep disabled to avoid overwhelming results
    neighboring_chunks_count: int = 0,
    metadata_filters: Optional[Dict[str, Any]] = None,
    filters_sql: Optional[str] = None,
    rerank: Optional[bool] = None,
    reranker_model: Optional[str] = None,
    **kwargs  # Framework-injected context
) -> AsyncGenerator[RetrievalResult, None]:
    """
    Search knowledge bases for relevant information using advanced search capabilities.
    
    This tool can search across all configured knowledge bases or target specific ones
    by UUID. Use list_knowledge_bases() first to discover available knowledge bases
    and their UUIDs for targeted searches.
    
    Args:
        query (str): The search query string to find relevant documents.
            Should be a natural language question or topic.
        kb_ids (Optional[List[str]], optional):
            List of knowledge base UUIDs to search. If None, searches all available
            knowledge bases. Use list_knowledge_bases() to get UUIDs.
            Examples: ["123e4567-e89b-12d3-a456-426614174000"]
        conversation_history (Optional[List[Dict[str, Any]]], optional): 
            Previous conversation context for enhanced search relevance.
            Not currently used but available for future enhancements.
        agent_name (Optional[str], optional): 
            Name of the calling agent for context.
        top_k (int, optional): 
            Maximum number of results to return across all knowledge bases.
            Results are ranked by relevance score. Defaults to 5.
        search_type (str, optional):
            Type of search to perform. Options: "semantic", "keyword", "hybrid".
            "hybrid" combines both semantic and keyword search for best results.
            Defaults to "hybrid".
        similarity_threshold (Optional[float], optional):
            Minimum similarity score for semantic results (0.0 to 1.0).
            Only applies to semantic results in hybrid mode.
        enable_query_rewrite (bool, optional):
            Enable LLM-powered query rewriting for better search results.
            Defaults to True for enhanced retrieval quality.
        enable_query_expansion (bool, optional): 
            Expand query with related terms for broader search coverage.
        enable_hyde (bool, optional): 
            Use HyDE (Hypothetical Document Embeddings) technique for better
            semantic matching.
        enable_surrounding_chunks (bool, optional): 
            Include neighboring chunks around each match for more context.
            Defaults to False to keep results focused.
        neighboring_chunks_count (int, optional): 
            Number of neighboring chunks to include around each match.
            Only used when enable_surrounding_chunks=True.
        metadata_filters (Optional[Dict[str, Any]], optional):
            Filters for document metadata to narrow search scope.

Returns:
    AsyncGenerator[RetrievalResult, None]: A generator yielding a single
    RetrievalResult with structured knowledge base search results.

    Examples:
        # Search all knowledge bases
        retrieval("What is customer churn?")
        
        # Search specific knowledge bases by UUID
        retrieval("pricing information", kb_ids=["uuid1", "uuid2"])
        
        # Get UUIDs first, then search
        kbs = list_knowledge_bases()
        target_uuids = [kb['id'] for kb in kbs if 'pricing' in kb['description']]
        retrieval("subscription costs", kb_ids=target_uuids)
    """
    
    # Use the shared search function with optional KB filtering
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
        kb_filter=kb_ids,  # NEW: Use provided KB IDs for filtering
        agent_name=agent_name,
        filters_sql=filters_sql,
        rerank=rerank,
        reranker_model=reranker_model
    )
    
    # Convert to Pydantic model for structured content type
    yield RetrievalResult(**result)


@tool(
    agent="MasterAgent",
    tags=["knowledge", "discovery"],
    group="Knowledge Management",
    icon="circle_stack",
    description="List all available knowledge bases with metadata including UUIDs for targeted searches"
)
async def list_knowledge_bases(
    name_filter: Optional[str] = None,
    **kwargs  # Framework-injected context
) -> pd.DataFrame:
    """
    List all available knowledge bases with their metadata for discovery and targeting.
    
    This tool provides essential information about knowledge bases including their UUIDs,
    which are required for targeted searches using the retrieval() tool. Use this tool
    to discover what knowledge bases are available before running targeted searches.
    
    Args:
        name_filter (Optional[str], optional):
            Optional case-insensitive filter to find knowledge bases by name.
            Useful for finding KBs related to specific topics or companies.
            Example: "mariana" will find "mariana_tek" knowledge base.
    
    Returns:
        pd.DataFrame: DataFrame with columns:
            - id (str): Knowledge base UUID - REQUIRED for targeted retrieval() calls
            - name (str): Human-readable knowledge base name
            - description (str): Detailed description of KB contents and purpose
            - chunk_count (int): Number of document chunks in the KB
            - file_count (int): Number of source files processed
            - tags (List[str]): Topic tags for categorization
            - group (str): Organization group (e.g., "Product Knowledge")
            - search_type (str): Default search type ("semantic", "hybrid", etc.)
            - created_at (str): Creation timestamp
            - updated_at (str): Last update timestamp
    
    Examples:
        # List all knowledge bases
        kbs = list_knowledge_bases()
        
        # Find knowledge bases about a specific topic
        pricing_kbs = list_knowledge_bases(name_filter="pricing")
        
        # Get UUIDs for targeted search
        kb_uuids = kbs[kbs['description'].str.contains('customer support')]['id'].tolist()
        retrieval("How to handle refunds?", kb_ids=kb_uuids)
        
        # Discover large knowledge bases
        large_kbs = kbs[kbs['chunk_count'] > 100]
    
    Note:
        The 'id' column contains UUIDs that must be used with retrieval(kb_ids=[...]) 
        for targeted knowledge base searches. Knowledge base names cannot be used
        for filtering - only UUIDs work for retrieval targeting.
    """
    try:
        # Get all available knowledge bases
        all_kbs = KnowledgeBase.list()
        
        if not all_kbs:
            logger.info("No knowledge bases found")
            # Return empty DataFrame with correct schema
            return pd.DataFrame(columns=[
                'id', 'name', 'description', 'chunk_count', 'file_count', 
                'tags', 'group', 'search_type', 'created_at', 'updated_at'
            ])
        
        # Collect KB metadata
        kb_data = []
        for kb in all_kbs:
            try:
                # Get basic metadata
                kb_dict = kb.to_dict()
                kb_stats = kb.get_stats()
                
                # Apply name filter if provided
                if name_filter:
                    if name_filter.lower() not in kb.name.lower():
                        continue
                
                # Build comprehensive metadata record
                kb_record = {
                    'id': kb.id,  # UUID - critical for retrieval targeting
                    'name': kb.name,
                    'description': kb.description,
                    'chunk_count': kb_stats.get('total_chunks', 0),
                    'file_count': len(kb.source_paths) if kb.source_paths else 0,
                    'tags': kb.tags if kb.tags else [],
                    'group': kb.group,
                    'search_type': kb_dict.get('search_type', 'semantic'),
                    'created_at': kb_stats.get('created_at', 'Unknown'),
                    'updated_at': kb_stats.get('updated_at', 'Unknown')
                }
                
                kb_data.append(kb_record)
                
            except Exception as e:
                logger.warning(f"Error getting metadata for KB '{kb.name}': {e}")
                # Include basic info even if detailed stats fail
                kb_data.append({
                    'id': kb.id,
                    'name': kb.name,
                    'description': getattr(kb, 'description', 'No description available'),
                    'chunk_count': 0,
                    'file_count': 0,
                    'tags': [],
                    'group': getattr(kb, 'group', 'Unknown'),
                    'search_type': 'semantic',
                    'created_at': 'Unknown',
                    'updated_at': 'Unknown'
                })
        
        # Create DataFrame for structured display
        df = pd.DataFrame(kb_data)
        
        # Sort by name for consistent display
        if not df.empty:
            df = df.sort_values('name').reset_index(drop=True)
        
        filter_msg = f" (filtered by '{name_filter}')" if name_filter else ""
        logger.info(f"Retrieved {len(df)} knowledge base(s){filter_msg}")
        
        return df
        
    except Exception as e:
        logger.error(f"Error listing knowledge bases: {e}")
        # Return empty DataFrame with error info
        error_df = pd.DataFrame({
            'id': ['error'],
            'name': [f"Error: {str(e)}"],
            'description': ['Failed to retrieve knowledge bases'],
            'chunk_count': [0],
            'file_count': [0],
            'tags': [[]],
            'group': ['Error'],
            'search_type': ['unknown'],
            'created_at': ['Unknown'],
            'updated_at': ['Unknown']
        })
        return error_df 


@tool(
    agent="MasterAgent",
    tags=["knowledge", "discovery"],
    group="Knowledge Management",
    icon="magnifying_glass",
    description="Describe metadata schema for selected knowledge bases so you can craft filters"
)
async def describe_kb_metadata(
    kb_ids: Optional[List[str]] = None,
    sample_size: int = 200,
    **kwargs
) -> pd.DataFrame:
    """
    Inspect documents' metadata across one or more KBs and return a compact schema summary
    including field names, inferred types, coverage percentage, and example values.
    """
    try:
        # Select KBs
        all_kbs = KnowledgeBase.list()
        selected = [kb for kb in all_kbs if (not kb_ids or kb.id in kb_ids)]
        rows = []
        for kb in selected:
            try:
                # Try to sample from vector DB mappings efficiently
                docs: List[Any] = []
                vdb = kb.vector_db
                if hasattr(vdb, 'doc_map') and vdb.doc_map:
                    # FAISS path
                    docs = list(vdb.doc_map.values())[:sample_size]
                elif hasattr(vdb, 'collection'):
                    # Chroma path
                    res = vdb.collection.get()
                    for i, doc_id in enumerate(res.get('ids', [])[:sample_size]):
                        docs.append(type('D', (), { 'id': doc_id, 'content': res['documents'][i], 'metadata': res['metadatas'][i] or {} }))
                else:
                    # Fallback: run a broad search to collect docs
                    docs = await kb.search("document", top_k=sample_size, similarity_threshold=0.0)

                # Aggregate metadata
                field_stats: Dict[str, Dict[str, Any]] = {}
                for d in docs:
                    md = getattr(d, 'metadata', {}) or {}
                    for k, v in md.items():
                        fs = field_stats.setdefault(k, { 'count': 0, 'types': set(), 'example': None })
                        fs['count'] += 1
                        fs['types'].add(type(v).__name__)
                        if fs['example'] is None and v is not None:
                            fs['example'] = v if isinstance(v, (str, int, float, bool)) else str(v)[:200]

                total = max(len(docs), 1)
                for k, fs in field_stats.items():
                    rows.append({
                        'kb_id': kb.id,
                        'kb_name': kb.name,
                        'field': k,
                        'types': ",".join(sorted(fs['types'])),
                        'coverage_pct': round(100.0 * fs['count'] / total, 2),
                        'example': fs['example']
                    })
            except Exception as e:
                logger.warning(f"Failed schema scan for KB '{kb.name}': {e}")
                continue

        df = pd.DataFrame(rows)
        if not df.empty:
            df = df.sort_values(['kb_name', 'coverage_pct'], ascending=[True, False]).reset_index(drop=True)
        return df
    except Exception as e:
        logger.error(f"Error describing KB metadata: {e}")
        return pd.DataFrame(columns=['kb_id','kb_name','field','types','coverage_pct','example'])