"""
KB Document Filtering Endpoint

Provides metadata-only document filtering without semantic search.
Useful for browsing, administrative views, and filtering by enriched metadata.
"""

from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text

from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.catalog_access import knowledge_base_catalog_access
from app.endpoints.knowledge_bases.helpers import KnowledgeBaseIdPath, get_authorized_kb_from_database
from app.endpoints.knowledge_bases.metadata_schema import (
    KnowledgeBaseMetadataSample,
    MetadataSchemaAnalysis,
    MetadataSchemaResponse,
    MultiKnowledgeBaseMetadataRequest,
    MultiKnowledgeBaseMetadataResponse,
    describe_metadata,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import get_async_session
from framework.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
)
from framework.knowledge.file_access import managed_file_read_predicate
from framework.knowledge.metadata_filters import validate_metadata_filters


@router.post(
    "/metadata-schema",
    response_model=MultiKnowledgeBaseMetadataResponse,
    response_model_exclude_none=True,
    summary="Describe sampled metadata across selected knowledge bases",
    description="Read up to 100 chunks per KB, across at most 25 readable active KBs. Not an exhaustive schema.",
)
async def get_multiple_kb_metadata_schema(
    http_request: Request,
    request: MultiKnowledgeBaseMetadataRequest,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> MultiKnowledgeBaseMetadataResponse:
    access = await knowledge_base_catalog_access(http_request, current_user)
    params = {**access.params, "kb_ids": [str(kb_id) for kb_id in request.kb_ids], "sample_size": request.sample_size}
    file_predicate = managed_file_read_predicate("CAST(:denied_files AS text[])", include_source_inventory=True)
    async with get_async_session() as session:
        # These SQL fragments come only from the shared authorization builder and file policy.
        # codeql[py/sql-injection]
        result = await session.execute(
            text(f"""
            WITH readable AS MATERIALIZED (
                SELECT k.id FROM knowledge_bases k
                WHERE k.id::text = ANY(CAST(:kb_ids AS text[]))
                  AND k.is_active = true AND k.available = true {access.sql}
            )
            SELECT k.id::text AS kb_id, COALESCE(sample.metadata, '[]'::jsonb) AS metadata
            FROM readable k
            LEFT JOIN LATERAL (
                SELECT jsonb_agg(d.chunk_metadata ORDER BY d.id) AS metadata
                FROM (
                    SELECT id, COALESCE(chunk_metadata, '{{}}'::jsonb) AS chunk_metadata FROM kb_documents
                    WHERE kb_id = k.id AND {file_predicate}
                    ORDER BY id LIMIT :sample_size
                ) d
            ) sample ON true
        """),
            params,
        )
        samples = {row["kb_id"]: row["metadata"] for row in result.mappings()}
    if set(samples) != set(params["kb_ids"]):
        # Fail the whole selection without revealing which missing, scoped or denied KB caused it.
        raise HTTPException(status_code=404, detail="One or more selected knowledge bases are unavailable.")
    metadata_rows = [metadata for kb_id in params["kb_ids"] for metadata in samples[kb_id] if metadata is not None]
    return MultiKnowledgeBaseMetadataResponse(
        fields=describe_metadata(metadata_rows),
        total_documents_analyzed=len(metadata_rows),
        samples=[
            KnowledgeBaseMetadataSample(kb_id=kb_id, sample_count=len(samples[str(kb_id)])) for kb_id in request.kb_ids
        ],
        sample_size=request.sample_size,
        timestamp=datetime.now(timezone.utc),
    )


class DocumentFilterRequest(BaseModel):
    """Request model for metadata-based document filtering."""

    model_config = ConfigDict(extra="forbid")

    metadata_filters: dict[str, Any] | None = Field(
        None,
        description="Metadata filters to apply (same format as search filters)",
        examples=[
            {"category": "Support"},
            {"urgency": ["Critical", "High"]},
            {"$and": [{"category": "Support"}, {"sentiment": "negative"}]},
        ],
    )
    limit: int | None = Field(100, ge=1, le=1000, description="Maximum number of documents to return")
    offset: int = Field(0, ge=0, description="Number of documents to skip (pagination)")
    sort_by: str | None = Field(
        None,
        description="Metadata field to sort by (e.g., 'last_modified', 'category', 'urgency')",
    )
    sort_order: str = Field("asc", description="Sort order: 'asc' or 'desc'", pattern="^(asc|desc)$")

    @field_validator("metadata_filters")
    @classmethod
    def validate_filters(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None:
            validate_metadata_filters(value)
        return value


class DocumentFilterResponse(BaseModel):
    """Response model for document filtering."""

    documents: list[dict[str, Any]] = Field(description="Filtered documents")
    total_returned: int = Field(description="Number of documents in this response")
    filters_applied: dict[str, Any] | None = Field(description="Filters that were applied")
    pagination: dict[str, Any] = Field(description="Pagination information")


@router.post(
    "/{knowledge_base_id}/documents/filter",
    summary="Filter KB Documents by Metadata",
    description=(
        "Filter documents in the knowledge base using metadata criteria WITHOUT semantic search. "
        "This is useful for browsing documents by category, tags, enriched metadata, etc. "
        "Supports the same filter syntax as search but doesn't require a query."
    ),
    response_model=DocumentFilterResponse,
    responses={
        200: {
            "description": "Documents filtered successfully",
            "content": {
                "application/json": {
                    "example": {
                        "documents": [
                            {
                                "id": "doc_123",
                                "content": "Customer support request...",
                                "metadata": {
                                    "category": "Support",
                                    "urgency": "Critical",
                                    "sentiment": "negative",
                                    "source_file": "ticket_001.docx",
                                },
                            }
                        ],
                        "total_returned": 1,
                        "filters_applied": {"category": "Support"},
                        "pagination": {"limit": 100, "offset": 0, "has_more": False},
                    }
                }
            },
        },
        404: {"description": "Knowledge base not found"},
        500: {"description": "Error filtering documents"},
    },
)
async def filter_kb_documents(
    http_request: Request,
    request: DocumentFilterRequest,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> DocumentFilterResponse:
    """
    Filter documents by metadata without semantic search.

    This endpoint allows you to browse and filter documents using metadata criteria
    without requiring a search query. Perfect for:

    - **Category browsing**: Get all documents in a specific category
    - **Administrative views**: Filter by document type, status, tags
    - **Enriched metadata filtering**: Filter by sentiment, urgency, custom fields
    - **Bulk operations**: Get documents matching criteria for processing

    ## Examples

    ### Get all Support category documents
    ```json
    {
      "metadata_filters": {"category": "Support"},
      "limit": 50
    }
    ```

    ### Get urgent documents with negative sentiment
    ```json
    {
      "metadata_filters": {
        "$and": [
          {"urgency": ["Critical", "High"]},
          {"sentiment": "negative"}
        ]
      },
      "sort_by": "last_modified",
      "sort_order": "desc"
    }
    ```

    ### Get documents with deadlines
    ```json
    {
      "metadata_filters": {"has_deadline": true},
      "limit": 20,
      "offset": 0
    }
    ```

    ### Browse by multiple categories
    ```json
    {
      "metadata_filters": {"category": ["Sales", "Marketing"]},
      "sort_by": "category"
    }
    ```
    """
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=http_request)

    # List documents with filters
    documents = await kb.list_documents(
        metadata_filters=request.metadata_filters,
        denied_resource_ids=runtime_denied_managed_file_document_ids(current_user, kb_id=str(kb.id))
        + runtime_denied_managed_file_names(current_user),
        limit=request.limit,
        offset=request.offset,
        sort_by=request.sort_by,
        sort_order=request.sort_order,
    )

    # Convert to response format
    docs_data = []
    for doc in documents:
        docs_data.append(
            {
                "id": doc.id,
                "content": doc.content[:500] + "..."
                if len(doc.content) > 500
                else doc.content,  # Truncate long content
                "content_length": len(doc.content),
                "metadata": doc.metadata,
            }
        )

    # Determine if there are more results
    has_more = request.limit is not None and len(documents) == request.limit  # Simplified check

    return DocumentFilterResponse(
        documents=docs_data,
        total_returned=len(docs_data),
        filters_applied=request.metadata_filters,
        pagination={
            "limit": request.limit,
            "offset": request.offset,
            "has_more": has_more,
            "returned": len(docs_data),
        },
    )


@router.get(
    "/{knowledge_base_id}/metadata-schema",
    summary="Get KB Metadata Schema",
    description="Describe observed metadata in a bounded sample of readable chunks. This is not an exhaustive schema.",
    response_model=MetadataSchemaResponse,
    response_model_exclude_none=True,
)
async def get_kb_metadata_schema(
    http_request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    sample_size: Annotated[int, Query(ge=10, le=1000, description="Maximum chunks in the metadata sample")] = 100,
) -> MetadataSchemaResponse:
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=http_request)
    sample_docs = await kb.list_documents(
        limit=sample_size,
        include_content=False,
        denied_resource_ids=runtime_denied_managed_file_document_ids(current_user, kb_id=str(kb.id))
        + runtime_denied_managed_file_names(current_user),
    )
    return MetadataSchemaResponse(
        fields=describe_metadata([doc.metadata for doc in sample_docs]),
        total_documents_analyzed=len(sample_docs),
        enrichment_enabled=bool(kb.enrichment_schema),
        analysis_metadata=MetadataSchemaAnalysis(
            timestamp=datetime.now(timezone.utc),
            kb_id=knowledge_base_id,
            kb_name=kb.name,
            sample_size=sample_size,
        ),
    )
