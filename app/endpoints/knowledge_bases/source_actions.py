"""Actions against retained source identities, independent of browser upload state."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Path, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator

from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import KnowledgeBaseIdPath, get_authorized_kb_from_database
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
)
from framework.knowledge.source_files import SourceGenerationConflict, SourceVersion
from framework.knowledge.source_jobs import submit_failed_source_retry_job
from framework.services.s3_service import get_s3_service


class SourceRetryTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    document_id: StrictStr = Field(min_length=1, max_length=255)
    generation: StrictStr = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

    @field_validator("document_id")
    @classmethod
    def exact_document_id(cls, value: str) -> str:
        if value != value.strip():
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
    "/{knowledge_base_id}/sources/retry", status_code=status.HTTP_202_ACCEPTED, response_model=SourceRetryResponse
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
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "source_retry_budget_unavailable", "message": "Budget context is unavailable for retry."},
        )
    try:
        submission = await submit_failed_source_retry_job(
            kb_id=UUID(kb.id),
            versions=[
                SourceVersion(document_id=source.document_id, generation=UUID(source.generation))
                for source in payload.sources
            ],
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_name,
            budget_context=current_user.runtime_budget_context,
            denied_document_ids=tuple(runtime_denied_managed_file_document_ids(current_user, kb_id=kb.id)),
            denied_file_names=tuple(runtime_denied_managed_file_names(current_user)),
        )
    except SourceGenerationConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "source_retry_conflict", "message": str(exc)},
        ) from exc
    return SourceRetryResponse(
        kb_id=UUID(kb.id),
        job_id=UUID(submission.job_id),
        files_queued=len(submission.versions),
        status="queued",
        sources=list(submission.versions),
    )


@router.delete("/{knowledge_base_id}/sources/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_retained_source(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    document_id: Annotated[str, Path(min_length=1, max_length=255)],
    generation: Annotated[str, Query(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> None:
    kb = await get_authorized_kb_from_database(
        str(knowledge_base_id), current_user, request=request, write=True, management=True
    )
    if document_id != document_id.strip():
        raise HTTPException(status_code=422, detail="Use the exact source identifier.")
    try:
        removal = await kb.vector_db.retire_source(
            version=SourceVersion(document_id=document_id, generation=UUID(generation)),
            denied_document_ids=tuple(runtime_denied_managed_file_document_ids(current_user, kb_id=kb.id)),
            denied_file_names=tuple(runtime_denied_managed_file_names(current_user)),
        )
    except SourceGenerationConflict as exc:
        raise HTTPException(status_code=409, detail={"code": "source_removal_conflict", "message": str(exc)}) from exc
    # Logical retirement is authoritative even when object-store cleanup fails.
    # The tombstone prevents any delayed worker from resurrecting its chunks.
    try:
        await get_s3_service(current_user.tenant_name).delete_kb_files(kb_id=kb.id, s3_keys=[removal.object_key])
    except Exception as exc:  # noqa: BLE001 - retirement has already committed
        logger.warning(f"Retired source cleanup failed for KB {kb.id}: {type(exc).__name__}")
