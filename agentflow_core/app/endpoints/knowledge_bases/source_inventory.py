"""Read-only, authorized projection of retained knowledge-base originals."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.endpoints.knowledge_bases import router
from agentflow_core.app.endpoints.knowledge_bases.authorization import (
    KnowledgeBaseIdPath,
    get_authorized_kb_from_database,
)
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.source_files import SourceFileState, read_source_file_page


class KnowledgeBaseSourceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    document_id: StrictStr
    original_filename: StrictStr | None
    media_type: StrictStr | None
    size_bytes: StrictInt | None = Field(ge=0)
    state: SourceFileState
    generation: UUID
    published_generation: UUID | None
    chunk_count: StrictInt = Field(ge=0)
    created_at: datetime
    updated_at: datetime


class KnowledgeBaseSourcesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kb_id: UUID
    sources: list[KnowledgeBaseSourceResponse]
    total_count: StrictInt = Field(ge=0)
    processing_count: StrictInt = Field(ge=0)
    has_more: bool
    next_cursor: StrictStr | None


@router.get(
    "/{knowledge_base_id}/sources",
    response_model=KnowledgeBaseSourcesResponse,
    responses=api_error_responses(403, 404, 409, 422),
)
async def list_knowledge_base_sources(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    after: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
) -> KnowledgeBaseSourcesResponse:
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=request, management=True)
    if after is not None and after != after.strip():
        raise ApiError(status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCode.INVALID_SOURCE_CURSOR, "Use an exact cursor.")
    page = await read_source_file_page(
        kb_id=knowledge_base_id,
        after_document_id=after,
        limit=limit,
        denied_document_ids=tuple(runtime_denied_managed_file_document_ids(current_user, kb_id=kb.id)),
        denied_file_names=tuple(runtime_denied_managed_file_names(current_user)),
    )
    if not page.inventory_managed:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.SOURCE_INVENTORY_UNTRACKED,
            "This knowledge base has files added before file tracking. Its content stays searchable; "
            "recreate the knowledge base to change its files.",
        )
    return KnowledgeBaseSourcesResponse(
        kb_id=knowledge_base_id,
        sources=[
            KnowledgeBaseSourceResponse.model_validate(
                source.model_dump(include=set(KnowledgeBaseSourceResponse.model_fields))
            )
            for source in page.sources
        ],
        total_count=page.total_count,
        processing_count=page.processing_count,
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )
