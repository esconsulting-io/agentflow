"""Sampled metadata descriptions for one or several knowledge bases."""

from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, Query, Request, status
from sqlalchemy import text

from app.api_errors import ApiError, api_error_responses
from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.authorization import KnowledgeBaseIdPath, get_authorized_kb_from_database
from app.endpoints.knowledge_bases.catalog_access import knowledge_base_catalog_access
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


@router.post(
    "/metadata-schema",
    response_model=MultiKnowledgeBaseMetadataResponse,
    response_model_exclude_none=True,
    summary="Describe sampled metadata across selected knowledge bases",
    description="Read up to 100 chunks per KB, across at most 25 readable active KBs. Not an exhaustive schema.",
    responses=api_error_responses(403, 404),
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
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            "knowledge_bases_unavailable",
            "One or more selected knowledge bases are unavailable.",
        )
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


@router.get(
    "/{knowledge_base_id}/metadata-schema",
    summary="Get KB Metadata Schema",
    description="Describe observed metadata in a bounded sample of readable chunks. This is not an exhaustive schema.",
    response_model=MetadataSchemaResponse,
    response_model_exclude_none=True,
    responses=api_error_responses(403, 404),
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
