from typing import Any, Literal

from fastapi import HTTPException, Path  # type: ignore
from pydantic import BaseModel, Field, field_validator

from app.endpoints.knowledge_bases import logger, router
from framework.knowledge.knowledge_base import KnowledgeBase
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
    from tools.internal.retrieval import search_knowledge_bases

    # Get KB from database
    kb = await get_kb_from_database(id)

    # Support vector_weight as alias for alpha (Agno-compatible)
    effective_alpha = search_request.alpha
    if effective_alpha is None and search_request.vector_weight is not None:
        effective_alpha = search_request.vector_weight
    
    # Search
    result = await search_knowledge_bases(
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
        kb_filter=[kb.id],
        agent_name=None,
    )
    
    # Transform to API contract (unwrap chunk objects and rename results → documents)
    raw_results = result.get("results", [])
    documents = []
    requested_search_type = search_request.search_type
    
    for item in raw_results:
        # Extract chunk from wrapper if present
        if isinstance(item, dict) and "chunk" in item:
            chunk_data = item["chunk"]
            # Ensure score is in metadata
            if "metadata" in chunk_data:
                if "score" not in chunk_data["metadata"]:
                    chunk_data["metadata"]["score"] = item.get("score", 0.0)
                # Map internal "fused" to the requested search type
                if chunk_data["metadata"].get("source") == "fused":
                    chunk_data["metadata"]["source"] = requested_search_type
            documents.append(chunk_data)
        else:
            # Already unwrapped
            documents.append(item)
    
    return {
        "documents": documents,
        "total_results": result.get("total_results", 0),
        "search_metadata": result.get("search_metadata", {}),
    }
