"""Sampled metadata descriptions for one or several knowledge bases."""

from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, Query, Request, status
from sqlalchemy import text

from app.api_errors import ApiError, api_error_responses
from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.authorization import KnowledgeBaseIdPath, get_authorized_kb_from_database
from app.endpoints.knowledge_bases.catalog_access import (
    denied_managed_file_identifiers,
    knowledge_base_catalog_access,
)
from app.endpoints.knowledge_bases.metadata_schema import (
    KnowledgeBaseMetadataSample,
    MetadataSchemaAnalysis,
    MetadataSchemaResponse,
    MultiKnowledgeBaseMetadataRequest,
    MultiKnowledgeBaseMetadataResponse,
    describe_metadata,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import get_async_session, tenant_asyncpg_connection
from framework.error_codes import ErrorCode
from framework.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
)
from framework.knowledge.vectordb.reads import sample_chunk_metadata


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
    kb_ids = [str(kb_id) for kb_id in request.kb_ids]
    async with get_async_session() as session:
        # The access SQL fragment comes only from the shared authorization builder.
        # codeql[py/sql-injection]
        result = await session.execute(
            text(f"""
            SELECT k.id::text AS kb_id FROM knowledge_bases k
            WHERE k.id::text = ANY(CAST(:kb_ids AS text[]))
              AND k.is_active = true AND k.available = true {access.sql}
        """),  # noqa: S608  # QRY-5: access/where fragments are fixed SQL from catalog_access; values are bound
            {**access.params, "kb_ids": kb_ids},
        )
        readable = set(result.scalars())
    if readable != set(kb_ids):
        # Fail the whole selection without revealing which missing, scoped or denied KB caused it.
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.KNOWLEDGE_BASES_UNAVAILABLE,
            "One or more selected knowledge bases are unavailable.",
        )
    async with tenant_asyncpg_connection() as conn:
        samples = await sample_chunk_metadata(
            conn,
            kb_ids=kb_ids,
            denied_resource_ids=denied_managed_file_identifiers(current_user),
            sample_size=request.sample_size,
        )
    metadata_rows = [metadata for kb_id in kb_ids for metadata in samples[kb_id]]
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
    async with tenant_asyncpg_connection() as conn:
        samples = await sample_chunk_metadata(
            conn,
            kb_ids=[str(kb.id)],
            denied_resource_ids=runtime_denied_managed_file_document_ids(current_user, kb_id=str(kb.id))
            + runtime_denied_managed_file_names(current_user),
            sample_size=sample_size,
        )
    sample_metadata = samples[str(kb.id)]
    return MetadataSchemaResponse(
        fields=describe_metadata(sample_metadata),
        total_documents_analyzed=len(sample_metadata),
        enrichment_enabled=bool(kb.enrichment_schema),
        analysis_metadata=MetadataSchemaAnalysis(
            timestamp=datetime.now(timezone.utc),
            kb_id=knowledge_base_id,
            kb_name=kb.name,
            sample_size=sample_size,
        ),
    )
