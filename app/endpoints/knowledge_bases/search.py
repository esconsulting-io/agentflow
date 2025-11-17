from typing import Any, Literal

from fastapi import Depends, HTTPException, Path  # type: ignore
from pydantic import BaseModel, Field, field_validator

from app.endpoints.knowledge_bases import logger, router
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.middleware.auth0_middleware import Auth0User, get_optional_user
from app.endpoints.knowledge_bases.helpers import get_kb_from_database


class SearchRequestModel(BaseModel):
    """Request model for knowledge base search with validation and documentation."""

    # Required fields
    query: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="The search query string to find relevant documents",
    )

    # Search configuration
    search_type: Literal["semantic", "keyword", "hybrid"] = Field(
        default="hybrid",
        description="Type of search to perform - hybrid combines semantic and keyword search for best results",
    )

    limit: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Maximum number of results to return (1-100)",
    )

    similarity_threshold: float | None = Field(
        default=0.1,
        ge=0.0,
        le=1.0,
        description="Minimum similarity score for results (0.0-1.0, applies to semantic search)",
    )

    # Advanced search options
    enable_query_rewrite: bool = Field(
        default=False,
        description="Enable LLM-powered query rewriting for better search results",
    )

    enable_query_expansion: bool = Field(
        default=False,
        description="Expand query with related terms for broader coverage",
    )

    enable_hyde: bool = Field(
        default=False,
        description="Use HyDE (Hypothetical Document Embeddings) technique",
    )

    enable_surrounding_chunks: bool = Field(
        default=False,
        description="Include neighboring chunks around matches for more context",
    )

    neighboring_chunks_count: int = Field(
        default=0,
        ge=0,
        le=10,
        description="Number of neighboring chunks to include (0-10)",
    )

    enable_mmr: bool = Field(
        default=True,
        description="Enable Maximal Marginal Relevance for diversity control (reduces redundant results)",
    )

    mmr_lambda: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="MMR balance: 1.0=max relevance, 0.0=max diversity (default: 0.5)",
    )

    # Filtering options
    metadata_filters: dict[str, Any] | None = Field(
        default=None, description="Filters for document metadata to narrow search scope"
    )

    filters_sql: str | None = Field(
        default=None,
        max_length=1000,
        description="SQL-style filter string for advanced filtering",
    )

    # Search tuning parameters (Agno-compatible naming)
    alpha: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Hybrid search weight: 0=keyword only, 1=semantic only (default: 0.5)",
    )
    
    vector_weight: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Alias for alpha (Agno-compatible). Hybrid search weight: 0=keyword only, 1=semantic only",
    )

    rrf_k: float | None = Field(
        default=None,
        ge=1.0,
        description="RRF (Reciprocal Rank Fusion) parameter for result merging",
    )

    freshness_boost: float | None = Field(default=None, ge=0.0, description="Boost factor for newer documents")

    freshness_half_life_days: float | None = Field(
        default=None, ge=1.0, description="Half-life in days for freshness scoring"
    )

    title_alpha: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Weighting for title field in multi-field search",
    )

    field_alphas: dict[str, float] | None = Field(
        default=None, description="Per-field weighting for multi-field search"
    )

    # Reranking options
    rerank: bool | None = Field(default=None, description="Enable result reranking for improved relevance")

    reranker_model: str | None = Field(default=None, max_length=200, description="Model to use for reranking results")



@router.post(
    "/{id}/search",
    summary="Search Knowledge Base",
    description="Search a specific knowledge base using various search methods and parameters",
    response_description="Search results with documents, metadata, and search statistics",
    responses={
        200: {
            "description": "Search completed successfully",
            "content": {
                "application/json": {
                    "example": {
                        "documents": [
                            {
                                "id": "doc_123",
                                "content": "Example document content...",
                                "metadata": {
                                    "filename": "example.pdf",
                                    "page": 1,
                                    "score": 0.95,
                                },
                            }
                        ],
                        "total_results": 5,
                        "search_metadata": {
                            "query": "example search",
                            "search_type": "hybrid",
                            "kb_name": "Example KB",
                        },
                    }
                }
            },
        },
        400: {"description": "Invalid search parameters"},
        404: {"description": "Knowledge base not found"},
        422: {"description": "Validation error in request data"},
        500: {"description": "Internal server error during search"},
    },
)
async def search_knowledge_base(
    search_request: SearchRequestModel,
    id: str = Path(..., description="UUID of the knowledge base to search"),
    current_user: Auth0User | None = Depends(get_optional_user),
) -> dict[str, Any]:
    """
    Search a knowledge base for relevant documents.

    This endpoint provides comprehensive search capabilities including:
    - **Semantic search**: Uses embeddings to find semantically similar content
    - **Keyword search**: Uses BM25 algorithm for exact term matching
    - **Hybrid search**: Combines semantic and keyword search for best results
    - **Advanced features**: Query rewriting, HyDE, surrounding chunks, and more

    Search results are ranked by relevance and can be filtered using metadata
    or SQL-style filters for precise control over returned documents.
    """
    # Get KB from database and ensure it's initialized
    kb = await get_kb_from_database(id)
    
    if not kb._initialized:
        try:
            await kb.initialize()
        except Exception as e:
            logger.error(f"Failed to initialize KB '{kb.name}' for search: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to initialize knowledge base: {str(e)}")

    # Support vector_weight as alias for alpha (Agno-compatible)
    effective_alpha = search_request.alpha
    if effective_alpha is None and search_request.vector_weight is not None:
        effective_alpha = search_request.vector_weight
    
    # Search directly using the KB's search method
    try:
        search_results = await kb.search(
            query=search_request.query,
            limit=search_request.limit,
            search_type=search_request.search_type,
            similarity_threshold=search_request.similarity_threshold,
            enable_query_rewrite=search_request.enable_query_rewrite,
            enable_query_expansion=search_request.enable_query_expansion,
            enable_hyde=search_request.enable_hyde,
            enable_surrounding_chunks=search_request.enable_surrounding_chunks,
            neighboring_chunks_count=search_request.neighboring_chunks_count,
            enable_mmr=search_request.enable_mmr,
            mmr_lambda=search_request.mmr_lambda,
            metadata_filters=search_request.metadata_filters,
            filters_sql=search_request.filters_sql,
            alpha=effective_alpha,
            rrf_k=search_request.rrf_k,
            freshness_boost=search_request.freshness_boost,
            freshness_half_life_days=search_request.freshness_half_life_days,
            title_alpha=search_request.title_alpha,
            field_alphas=search_request.field_alphas,
            rerank=search_request.rerank,
            reranker_model=search_request.reranker_model,
        )
    except Exception as e:
        logger.error(f"Search failed for KB '{kb.name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Search failed: {str(e)}")
    
    # Convert search results to the expected format
    # search_results is a list of Document objects with scores in metadata
    result = {
        "results": [{"chunk": doc, "score": doc.metadata.get("score", 0.0)} for doc in search_results],
        "total_results": len(search_results),
        "search_metadata": {
            "query": search_request.query,
            "search_type": search_request.search_type,
            "limit": search_request.limit,
            "similarity_threshold": search_request.similarity_threshold or 0.1,
            "threshold_applied_to": "semantic_only" if search_request.search_type == "hybrid" else "all_results",
            "explanation": f"Found {len(search_results)} results" if search_results else "No results found",
            "knowledge_bases_searched": [kb.name],
            "advanced_features": {
                "query_rewrite": search_request.enable_query_rewrite or False,
                "query_expansion": search_request.enable_query_expansion or False,
                "hyde": search_request.enable_hyde or False,
                "surrounding_chunks": search_request.enable_surrounding_chunks or False,
                "neighboring_chunks_count": search_request.neighboring_chunks_count or 0,
                "enable_mmr": search_request.enable_mmr if search_request.enable_mmr is not None else True,
                "mmr_lambda": search_request.mmr_lambda or 0.5,
            },
        },
    }
    
    # Transform to API contract matching frontend TypeScript interface
    raw_results = result.get("results", [])
    results = []
    requested_search_type = search_request.search_type
    
    for item in raw_results:
        # Extract chunk from wrapper if present
        if isinstance(item, dict) and "chunk" in item:
            doc = item["chunk"]
            score = item.get("score", 0.0)
        else:
            # Item is a Document object (Pydantic model or dict)
            doc = item
            score = item.get("score", 0.0) if isinstance(item, dict) else getattr(item, "score", 0.0)
        
        # Convert Document to dict if it's a Pydantic model
        if hasattr(doc, "model_dump"):
            chunk_data = doc.model_dump()
        elif hasattr(doc, "dict"):
            chunk_data = doc.dict()
        else:
            chunk_data = dict(doc) if isinstance(doc, dict) else {"id": str(doc.id), "content": doc.content, "metadata": doc.metadata}
        
        # Extract metadata fields to top-level for frontend compatibility
        metadata = chunk_data.get("metadata", {})
        
        # Ensure score is in metadata and handle "fused" source
        if "score" not in metadata:
            metadata["score"] = score
        if metadata.get("source") == "fused":
            metadata["source"] = requested_search_type
        
        # Build chunk object with top-level fields expected by frontend
        # Extract chunk_index from metadata or chunk_data (backend uses both locations)
        # Use 'is not None' to handle 0 correctly
        chunk_index = metadata.get("chunk_index")
        if chunk_index is None:
            chunk_index = metadata.get("kb_chunk_index")
        if chunk_index is None:
            chunk_index = chunk_data.get("chunk_index")
        if chunk_index is None:
            chunk_index = 0
        
        chunk = {
            "id": chunk_data.get("id", ""),
            "content": chunk_data.get("content", ""),
            # Include other fields from backend response first
            **{k: v for k, v in chunk_data.items() if k not in ["id", "content", "metadata", "source_file", "chunk_index", "char_count", "word_count"]},
            # Then set required top-level fields (these will override any from spread)
            "metadata": metadata,
            "source_file": metadata.get("source_file", ""),
            "chunk_index": chunk_index,
            "char_count": len(chunk_data.get("content", "")),
            "word_count": len(chunk_data.get("content", "").split()),
        }
        
        results.append({
            "chunk": chunk,
            "score": score
        })
    
    return {
        "results": results,
        "total_results": result.get("total_results", 0),
        "search_metadata": result.get("search_metadata", {}),
    }
