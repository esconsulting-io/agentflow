from typing import Any, Literal

from fastapi import HTTPException, Path  # type: ignore
from fastapi.responses import Response  # type: ignore
from pydantic import BaseModel, Field, field_validator

from framework.knowledge.knowledge_base import KnowledgeBase

from app.endpoints.knowledge_bases import logger, router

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

    top_k: int = Field(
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

    # Filtering options
    metadata_filters: dict[str, Any] | None = Field(
        default=None, description="Filters for document metadata to narrow search scope"
    )

    filters_sql: str | None = Field(
        default=None,
        max_length=1000,
        description="SQL-style filter string for advanced filtering",
    )

    # Search tuning parameters
    alpha: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Weighting parameter for hybrid search (0=keyword only, 1=semantic only)",
    )

    rrf_k: float | None = Field(
        default=None,
        ge=1.0,
        description="RRF (Reciprocal Rank Fusion) parameter for result merging",
    )

    freshness_boost: float | None = Field(
        default=None, ge=0.0, description="Boost factor for newer documents"
    )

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
    rerank: bool | None = Field(
        default=None, description="Enable result reranking for improved relevance"
    )

    reranker_model: str | None = Field(
        default=None, max_length=200, description="Model to use for reranking results"
    )

    @field_validator("query")
    @classmethod
    def validate_query(cls, v):
        """Ensure query is not just whitespace."""
        if not v or not v.strip():
            raise ValueError("Query cannot be empty or whitespace only")
        return v.strip()

    @field_validator("field_alphas")
    @classmethod
    def validate_field_alphas(cls, v):
        """Validate field alpha values are between 0 and 1."""
        if v:
            for field, alpha in v.items():
                if not (0.0 <= alpha <= 1.0):
                    raise ValueError(
                        f'Field alpha for "{field}" must be between 0.0 and 1.0'
                    )
        return v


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
    try:
        from tools.internal.retrieval import search_knowledge_bases

        # Validate knowledge base exists
        kb = KnowledgeBase.get(id)
        if not kb:
            logger.warning(f"Search attempted on non-existent KB: {id}")
            raise HTTPException(
                status_code=404, detail=f"Knowledge base with ID '{id}' not found"
            )

        # Validate query is not empty (additional check beyond Pydantic)
        if not search_request.query or not search_request.query.strip():
            raise HTTPException(
                status_code=400,
                detail="Query parameter is required and cannot be empty",
            )

        # Perform search using validated parameters
        try:
            result = await search_knowledge_bases(
                query=search_request.query,
                top_k=search_request.top_k,
                search_type=search_request.search_type,
                similarity_threshold=search_request.similarity_threshold,
                enable_query_rewrite=search_request.enable_query_rewrite,
                enable_query_expansion=search_request.enable_query_expansion,
                enable_hyde=search_request.enable_hyde,
                enable_surrounding_chunks=search_request.enable_surrounding_chunks,
                neighboring_chunks_count=search_request.neighboring_chunks_count,
                metadata_filters=search_request.metadata_filters,
                filters_sql=search_request.filters_sql,
                alpha=search_request.alpha,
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

        except Exception as e:
            logger.error(f"Search failed for KB '{kb.name}' with error: {e}", exc_info=True)
            raise

        # Log successful search
        total_results = result.get("total_results", 0)
        query_preview = (
            search_request.query[:50] + "..."
            if len(search_request.query) > 50
            else search_request.query
        )
        logger.info(
            f"Search completed for KB '{id}' (name: '{kb.name}') - "
            f"Query: '{query_preview}' - "
            f"Type: {search_request.search_type} - "
            f"Results: {total_results}"
        )

        return result

    except HTTPException:
        # Re-raise HTTP exceptions (404, 400, etc.)
        raise
    except ValueError as e:
        # Handle validation errors from our custom validators
        logger.warning(f"Validation error in search for KB '{id}': {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        # Handle unexpected errors
        logger.error(f"Unexpected error searching KB '{id}': {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred during search. Please try again.",
        )
