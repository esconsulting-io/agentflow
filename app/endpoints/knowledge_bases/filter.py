"""
KB Document Filtering Endpoint

Provides metadata-only document filtering without semantic search.
Useful for browsing, administrative views, and filtering by enriched metadata.
"""

from datetime import datetime
from typing import Any

from fastapi import Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field

from app.endpoints.knowledge_bases import logger, router
from framework.knowledge.knowledge_base import KnowledgeBase
from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from framework.middleware.auth0_middleware import Auth0User, get_current_user


class DocumentFilterRequest(BaseModel):
    """Request model for metadata-based document filtering."""

    metadata_filters: dict[str, Any] | None = Field(
        None,
        description="Metadata filters to apply (same format as search filters)",
        examples=[
            {"category": "Support"},
            {"urgency": ["Critical", "High"]},
            {"$and": [{"category": "Support"}, {"sentiment": "negative"}]},
        ],
    )
    limit: int | None = Field(
        100, ge=1, le=1000, description="Maximum number of documents to return"
    )
    offset: int = Field(0, ge=0, description="Number of documents to skip (pagination)")
    sort_by: str | None = Field(
        None,
        description="Metadata field to sort by (e.g., 'last_modified', 'category', 'urgency')",
    )
    sort_order: str = Field(
        "asc", description="Sort order: 'asc' or 'desc'", pattern="^(asc|desc)$"
    )


class DocumentFilterResponse(BaseModel):
    """Response model for document filtering."""

    documents: list[dict[str, Any]] = Field(description="Filtered documents")
    total_returned: int = Field(description="Number of documents in this response")
    filters_applied: dict[str, Any] | None = Field(
        description="Filters that were applied"
    )
    pagination: dict[str, Any] = Field(description="Pagination information")


@router.post(
    "/{id}/documents/filter",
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
    request: DocumentFilterRequest,
    id: str = Path(..., description="UUID of the knowledge base"),
    current_user: Auth0User = Depends(get_current_user),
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
    try:
        kb = await get_kb_from_database(id)
        if not kb:
            raise HTTPException(
                status_code=404, detail=f"Knowledge base '{id}' not found"
            )

        # List documents with filters
        documents = await kb.list_documents(
            metadata_filters=request.metadata_filters,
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
        has_more = (
            request.limit is not None and len(documents) == request.limit
        )  # Simplified check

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

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error filtering documents for KB '{id}': {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"Error filtering documents: {str(e)}"
        ) from e


@router.get(
    "/{id}/metadata-schema",
    summary="Get KB Metadata Schema",
    description=(
        "Analyze documents in the knowledge base to discover available metadata fields "
        "and their possible values. Returns only fields that actually exist in the data."
    ),
)
async def get_kb_metadata_schema(
    id: str = Path(..., description="UUID of the knowledge base"),
    sample_size: int = Query(100, ge=10, le=1000, description="Number of documents to sample for analysis"),
    current_user: Auth0User = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Analyze KB documents to discover available metadata fields and values.
    
    This endpoint inspects the actual metadata from documents in the KB to build
    a dynamic schema showing what fields are available and what values they contain.
    Perfect for building dynamic filter UIs that only show relevant options.
    """
    try:
        kb = await get_kb_from_database(id)
        if not kb:
            raise HTTPException(
                status_code=404, detail=f"Knowledge base '{id}' not found"
            )
        
        # Sample documents to analyze metadata
        sample_docs = await kb.list_documents(limit=sample_size)
        
        if not sample_docs:
            return {
                "fields": [],
                "total_documents_analyzed": 0,
                "enrichment_enabled": bool(kb.enrichment_schema)
            }
        
        # Analyze metadata to discover fields and values
        field_analysis = {}
        
        for doc in sample_docs:
            # Get flattened metadata (includes both direct fields and custom)
            if hasattr(doc.metadata, '_to_mapping'):
                metadata = doc.metadata._to_mapping()
            else:
                metadata = dict(doc.metadata) if doc.metadata else {}
            
            # Also include custom metadata
            if hasattr(doc.metadata, 'custom') and doc.metadata.custom:
                metadata.update(doc.metadata.custom)
            
            for field, value in metadata.items():
                if value is None or value == '':
                    continue
                    
                if field not in field_analysis:
                    field_analysis[field] = {
                        'type': None,
                        'values': set(),
                        'count': 0
                    }
                
                field_analysis[field]['count'] += 1
                
                # Determine field type and collect values
                if isinstance(value, bool):
                    field_analysis[field]['type'] = 'boolean'
                    field_analysis[field]['values'].add(str(value).lower())
                elif isinstance(value, (int, float)):
                    field_analysis[field]['type'] = 'number'
                    # For numbers, don't collect all values, just note the range
                    if 'min' not in field_analysis[field]:
                        field_analysis[field]['min'] = value
                        field_analysis[field]['max'] = value
                    else:
                        field_analysis[field]['min'] = min(field_analysis[field]['min'], value)
                        field_analysis[field]['max'] = max(field_analysis[field]['max'], value)
                elif isinstance(value, list):
                    # Handle array values (like http_method_type: ["GET", "POST"])
                    field_analysis[field]['type'] = 'select'  # Arrays are always select (multi-select)
                    for item in value:
                        if item and len(field_analysis[field]['values']) < 50:
                            field_analysis[field]['values'].add(str(item))
                elif isinstance(value, str):
                    # First check for known enriched metadata field types
                    if field in ['sentiment'] or field.endswith('_sentiment'):
                        field_analysis[field]['type'] = 'select'  # sentiment is always select type
                    elif field in ['category', 'content_category', 'urgency', 'priority', 'department'] or field.endswith('_category'):
                        field_analysis[field]['type'] = 'select'  # categories are select types
                    elif 'method' in field.lower() and ('http' in field.lower() or 'api' in field.lower() or field.endswith('_type')):
                        field_analysis[field]['type'] = 'select'  # HTTP methods are select
                    # Try to detect date fields (only for actual date-related field names)
                    elif any(date_indicator in field.lower() for date_indicator in ['date', 'time', 'created', 'modified', '_at']):
                        field_analysis[field]['type'] = 'date'
                    # For text fields with limited unique values, treat as select
                    elif len(field_analysis[field]['values']) < 20:
                        field_analysis[field]['type'] = 'select'
                    else:
                        field_analysis[field]['type'] = 'text'
                    
                    # Collect sample values for select fields
                    if len(field_analysis[field]['values']) < 50:  # Reasonable limit
                        field_analysis[field]['values'].add(str(value))
        
        # Convert analysis to frontend format
        fields = []
        for field_name, analysis in field_analysis.items():
            # Skip internal/technical fields that aren't useful for filtering
            if field_name in ['id', 'content', 'embeddings', 'vector', 'chunk_quality']:
                continue
                
            field_info = {
                'value': field_name,
                'label': field_name.replace('_', ' ').title(),
                'type': analysis['type'] or 'text',
                'description': f"Found in {analysis['count']}/{len(sample_docs)} documents",
                'coverage': round(analysis['count'] / len(sample_docs) * 100, 1)
            }
            
            # Add possible values for select fields
            if analysis['type'] in ['select', 'boolean'] and analysis['values']:
                values_list = sorted(list(analysis['values']))
                field_info['possibleValues'] = values_list[:20]  # Limit to reasonable number
                field_info['sampleValues'] = values_list[:5]
            
            # Add range info for numbers
            elif analysis['type'] == 'number' and 'min' in analysis:
                field_info['min'] = analysis['min']
                field_info['max'] = analysis['max']
                field_info['sampleValues'] = [str(analysis['min']), str(analysis['max'])]
            
            fields.append(field_info)
        
        # Sort by coverage (most common fields first) then by name
        fields.sort(key=lambda x: (-x['coverage'], x['label']))
        
        return {
            "fields": fields,
            "total_documents_analyzed": len(sample_docs),
            "enrichment_enabled": bool(kb.enrichment_schema),
            "analysis_metadata": {
                "timestamp": datetime.now().isoformat(),
                "kb_id": id,
                "kb_name": kb.name
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error analyzing KB metadata schema for '{id}': {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"Error analyzing metadata schema: {str(e)}"
        ) from e
