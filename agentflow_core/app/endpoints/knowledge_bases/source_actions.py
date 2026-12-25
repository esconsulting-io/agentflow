"""Actions against retained source identities, independent of browser upload state."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Path, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.knowledge_bases import router
from agentflow_core.app.endpoints.knowledge_bases.authorization import (
    KnowledgeBaseIdPath,
    get_authorized_kb_from_database,
)
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.batch.source_jobs import submit_failed_source_retry_job
from agentflow_core.domain_errors import SourceGenerationConflict
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.source_files import SourceVersion
from agentflow_core.utils.validation import is_unpadded_str


class SourceRetryTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    document_id: StrictStr = Field(min_length=1, max_length=255)
    generation: UUID = Field(strict=False)

    @field_validator("document_id")
    @classmethod
    def exact_document_id(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("document_id must be an exact non-empty identifier")
        return value


class SourceRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sources: list[SourceRetryTarget] = Field(min_length=1, max_length=1000)

    @field_validator("sources")
    @classmethod
    def unique_sources(cls, value: list[SourceRetryTarget]) -> list[SourceRetryTarget]:
        if len({source.document_id for source in value}) != len(value):
            raise ValueError("Source retry targets must refer to unique documents")
        return value


class SourceRetryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kb_id: UUID
    job_id: UUID
    files_queued: StrictInt = Field(ge=1, le=1000)
    status: Literal["queued"]
    sources: list[SourceVersion]


@router.post(
    "/{knowledge_base_id}/sources/retry",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=SourceRetryResponse,
    responses=api_error_responses(403, 404, 409, 503),
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def retry_failed_sources(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    payload: SourceRetryRequest,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> SourceRetryResponse:
    """Queue a retry from retained originals; poll the returned batch job for progress."""
    kb = await get_authorized_kb_from_database(
        str(knowledge_base_id), current_user, request=request, write=True, management=True
    )
    current_user = await get_execution_principal(request, current_user)
    if current_user.runtime_budget_context is None:
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            ErrorCode.SOURCE_RETRY_BUDGET_UNAVAILABLE,
            "Budget context is unavailable for retry.",
        )
    try:
        submission = await submit_failed_source_retry_job(
            kb_id=UUID(kb.id),
            versions=[
                SourceVersion(document_id=source.document_id, generation=source.generation)
                for source in payload.sources
            ],
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_name,
            budget_context=current_user.runtime_budget_context,
            denied_document_ids=tuple(runtime_denied_managed_file_document_ids(current_user, kb_id=kb.id)),
            denied_file_names=tuple(runtime_denied_managed_file_names(current_user)),
        )
    except SourceGenerationConflict as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.SOURCE_RETRY_CONFLICT, str(exc)) from exc
    return SourceRetryResponse(
        kb_id=UUID(kb.id),
        job_id=UUID(submission.job_id),
        files_queued=len(submission.versions),
        status="queued",
        sources=list(submission.versions),
    )


@router.delete(
    "/{knowledge_base_id}/sources/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(403, 404, 409, 422),
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def remove_retained_source(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    document_id: Annotated[str, Path(min_length=1, max_length=255)],
    generation: Annotated[UUID, Query()],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> Response:
    kb = await get_authorized_kb_from_database(
        str(knowledge_base_id), current_user, request=request, write=True, management=True
    )
    if document_id != document_id.strip():
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCode.INVALID_SOURCE_ID, "Use the exact source identifier."
        )
    try:
        removal = await kb.vector_db.retire_source(
            version=SourceVersion(document_id=document_id, generation=generation),
            denied_document_ids=tuple(runtime_denied_managed_file_document_ids(current_user, kb_id=kb.id)),
            denied_file_names=tuple(runtime_denied_managed_file_names(current_user)),
        )
    except SourceGenerationConflict as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.SOURCE_REMOVAL_CONFLICT, str(exc)) from exc
    headers = {"X-KB-Object-Deletion-Id": str(removal.deletion_id)} if removal.deletion_id is not None else {}
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=headers)
