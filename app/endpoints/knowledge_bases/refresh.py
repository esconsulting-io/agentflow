"""Knowledge-base refresh and reindex submission plus durable status endpoints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Path, Request, status  # type: ignore

from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.helpers import (
    KnowledgeBaseIdPath,
    get_authorized_kb_from_database,
    selected_knowledge_base_operation_scope,
)
from app.endpoints.knowledge_bases.response_models import (
    KnowledgeBaseDocumentRefreshResponse,
    KnowledgeBaseRefreshApiError,
    KnowledgeBaseRefreshCompletedResponse,
    KnowledgeBaseRefreshError,
    KnowledgeBaseRefreshFailedResponse,
    KnowledgeBaseRefreshJobResponse,
    KnowledgeBaseRefreshPendingResponse,
    KnowledgeBaseRefreshProgress,
    KnowledgeBaseRefreshResult,
    KnowledgeBaseRefreshStatus,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.batch.job_store import get_results, get_status, parse_job_metadata
from framework.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
)
from framework.knowledge.refresh import (
    KB_REFRESH_OPERATION,
    KB_REINDEX_OPERATION,
    IndexJobConflictError,
    RefreshJobSubmission,
    reconcile_refresh_finalization,
    submit_refresh_job,
    submit_reindex_job,
)
from framework.knowledge.source_files import SourceGenerationConflict
from framework.security.redaction import redact_text

MAX_REFRESH_ERROR_LENGTH = 1000


@dataclass(frozen=True)
class _IndexJobKind:
    """Route-facing identity of one durable index-mutating operation."""

    operation: str
    prefix: str
    label: str
    failed_code: Literal["refresh_failed", "reindex_failed"]
    cancelled_code: Literal["refresh_cancelled", "reindex_cancelled"]


_REFRESH_KIND = _IndexJobKind(
    operation=KB_REFRESH_OPERATION,
    prefix="refresh",
    label="Refresh",
    failed_code="refresh_failed",
    cancelled_code="refresh_cancelled",
)
_REINDEX_KIND = _IndexJobKind(
    operation=KB_REINDEX_OPERATION,
    prefix="reindex",
    label="Reindex",
    failed_code="reindex_failed",
    cancelled_code="reindex_cancelled",
)


def _job_error(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def _redacted_job_error(value: Any) -> str:
    message = " ".join(redact_text(str(value)).split())
    if len(message) > MAX_REFRESH_ERROR_LENGTH:
        return f"{message[:MAX_REFRESH_ERROR_LENGTH].rstrip()}..."
    return message


def _strict_job_counter(job: dict[str, Any], field_name: str, *, kind: _IndexJobKind) -> int:
    value = job.get(field_name)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_job_error(f"{kind.prefix}_invalid_state", f"{kind.label} job has an invalid {field_name}"),
        )
    return value


def _strict_job_uuid(job: dict[str, Any], *, kind: _IndexJobKind) -> UUID:
    value = job.get("id")
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_job_error(f"{kind.prefix}_invalid_state", f"{kind.label} job has an invalid job ID"),
        )
    try:
        return UUID(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_job_error(f"{kind.prefix}_invalid_state", f"{kind.label} job has an invalid job ID"),
        ) from exc


def _validated_index_job(job: dict[str, Any], *, kb_id: str, tenant_id: str, kind: _IndexJobKind) -> dict[str, Any]:
    try:
        metadata = parse_job_metadata(job)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_job_error(f"{kind.prefix}_not_found", f"{kind.label} job not found"),
        ) from exc
    config = metadata.get("config")
    if (
        metadata.get("operation") != kind.operation
        or metadata.get("tenant_id") != tenant_id
        or not isinstance(config, dict)
        or config.get("kb_id") != kb_id
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_job_error(f"{kind.prefix}_not_found", f"{kind.label} job not found"),
        )
    return job


async def _index_job_response(
    job: dict[str, Any], *, kb_id: str, kind: _IndexJobKind
) -> KnowledgeBaseRefreshJobResponse:
    raw_status = job.get("status")
    if not isinstance(raw_status, str):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_job_error(f"{kind.prefix}_invalid_state", f"{kind.label} job has an invalid persisted status"),
        )
    try:
        job_status = KnowledgeBaseRefreshStatus(raw_status)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_job_error(f"{kind.prefix}_invalid_state", f"{kind.label} job has an unsupported persisted status"),
        ) from exc

    processed = _strict_job_counter(job, "processed_items", kind=kind)
    total = _strict_job_counter(job, "total_items", kind=kind)
    if processed > total:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_job_error(f"{kind.prefix}_invalid_state", f"{kind.label} job has invalid progress counters"),
        )
    percent = 0.0 if total == 0 else min(100.0, max(0.0, processed / total * 100))
    result: KnowledgeBaseRefreshResult | None = None
    if job_status == KnowledgeBaseRefreshStatus.COMPLETED:
        job_uuid = _strict_job_uuid(job, kind=kind)
        try:
            records = await get_results(str(job_uuid), offset=0, limit=1)
        except Exception as exc:  # noqa: BLE001 - status must expose a structured failure.
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=_job_error(
                    f"{kind.prefix}_result_unavailable", f"Completed {kind.prefix} result is unavailable"
                ),
            ) from exc
        raw_result = records[0].get("result") if records else None
        if not isinstance(raw_result, dict):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=_job_error(
                    f"{kind.prefix}_result_missing", f"Completed {kind.prefix} job has no durable result"
                ),
            )
        try:
            result = KnowledgeBaseRefreshResult.model_validate(raw_result)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=_job_error(
                    f"{kind.prefix}_result_invalid", f"Completed {kind.prefix} job has an invalid result"
                ),
            ) from exc

    common = {
        "job_id": _strict_job_uuid(job, kind=kind),
        "kb_id": UUID(kb_id),
        "progress": KnowledgeBaseRefreshProgress(processed=processed, total=total, percent=percent),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "completed_at": job.get("completed_at"),
    }
    if job_status == KnowledgeBaseRefreshStatus.QUEUED:
        return KnowledgeBaseRefreshPendingResponse(status=KnowledgeBaseRefreshStatus.QUEUED, **common)
    if job_status == KnowledgeBaseRefreshStatus.PROCESSING:
        return KnowledgeBaseRefreshPendingResponse(status=KnowledgeBaseRefreshStatus.PROCESSING, **common)
    if job_status == KnowledgeBaseRefreshStatus.COMPLETED:
        assert result is not None
        return KnowledgeBaseRefreshCompletedResponse(
            status=KnowledgeBaseRefreshStatus.COMPLETED, result=result, **common
        )
    if job_status == KnowledgeBaseRefreshStatus.FAILED:
        return KnowledgeBaseRefreshFailedResponse(
            status=KnowledgeBaseRefreshStatus.FAILED,
            error=KnowledgeBaseRefreshError(
                code=kind.failed_code,
                message=_redacted_job_error(job.get("error") or f"{kind.label} failed"),
            ),
            **common,
        )
    return KnowledgeBaseRefreshFailedResponse(
        status=KnowledgeBaseRefreshStatus.CANCELLED,
        error=KnowledgeBaseRefreshError(
            code=kind.cancelled_code,
            message=_redacted_job_error(job.get("error") or f"{kind.label} cancelled"),
        ),
        **common,
    )


async def _submitted_job_response(
    submission: RefreshJobSubmission,
    *,
    kb_id: str,
    tenant_id: str,
    kind: _IndexJobKind,
) -> KnowledgeBaseRefreshJobResponse:
    job = await get_status(submission.job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_job_error(
                f"{kind.prefix}_job_missing", f"{kind.label} job was submitted but could not be read back"
            ),
        )
    _validated_index_job(job, kb_id=kb_id, tenant_id=tenant_id, kind=kind)
    return await _index_job_response(job, kb_id=kb_id, kind=kind)


@router.post(
    "/{knowledge_base_id}/refresh",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=KnowledgeBaseRefreshJobResponse,
    summary="Queue a durable knowledge-base refresh",
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": KnowledgeBaseRefreshApiError},
        status.HTTP_404_NOT_FOUND: {"model": KnowledgeBaseRefreshApiError},
        status.HTTP_409_CONFLICT: {"model": KnowledgeBaseRefreshApiError},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": KnowledgeBaseRefreshApiError},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": KnowledgeBaseRefreshApiError},
    },
)
async def refresh_knowledge_base(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> KnowledgeBaseRefreshJobResponse:
    """Return a queued job; poll the sibling status route until terminal."""
    kb_id = str(knowledge_base_id)
    # Preserve the KB authorization error verbatim. A missing or inaccessible
    # KB is distinct from a missing refresh job and must not be reported as
    # the latter to clients.
    kb = await get_authorized_kb_from_database(kb_id, current_user, request=request, write=True)
    _, current_user = await selected_knowledge_base_operation_scope(request, current_user)
    if current_user.runtime_budget_context is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_job_error(
                "refresh_budget_unavailable", "Budget context is unavailable for knowledge-base refresh."
            ),
        )
    try:
        submission = await submit_refresh_job(
            kb=kb,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_name,
            budget_context=current_user.runtime_budget_context,
        )
    except IndexJobConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_job_error("refresh_conflict", redact_text(str(exc))),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_job_error("refresh_not_supported", redact_text(str(exc))),
        ) from exc

    return await _submitted_job_response(
        submission, kb_id=kb_id, tenant_id=current_user.tenant_name, kind=_REFRESH_KIND
    )


@router.post(
    "/{knowledge_base_id}/reindex",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=KnowledgeBaseRefreshJobResponse,
    summary="Queue a durable knowledge-base reindex from stored source files",
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": KnowledgeBaseRefreshApiError},
        status.HTTP_404_NOT_FOUND: {"model": KnowledgeBaseRefreshApiError},
        status.HTTP_409_CONFLICT: {"model": KnowledgeBaseRefreshApiError},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": KnowledgeBaseRefreshApiError},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": KnowledgeBaseRefreshApiError},
    },
)
async def reindex_knowledge_base(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> KnowledgeBaseRefreshJobResponse:
    """Re-chunk and re-embed every stored source file with the KB's current settings."""
    kb_id = str(knowledge_base_id)
    kb = await get_authorized_kb_from_database(kb_id, current_user, request=request, write=True, management=True)
    _, current_user = await selected_knowledge_base_operation_scope(request, current_user)
    if current_user.runtime_budget_context is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_job_error(
                "reindex_budget_unavailable", "Budget context is unavailable for knowledge-base reindex."
            ),
        )
    try:
        submission = await submit_reindex_job(
            kb=kb,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_name,
            budget_context=current_user.runtime_budget_context,
            denied_document_ids=tuple(runtime_denied_managed_file_document_ids(current_user, kb_id=kb.id)),
            denied_file_names=tuple(runtime_denied_managed_file_names(current_user)),
        )
    except (IndexJobConflictError, SourceGenerationConflict) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_job_error("reindex_conflict", redact_text(str(exc))),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_job_error("reindex_not_supported", redact_text(str(exc))),
        ) from exc

    return await _submitted_job_response(
        submission, kb_id=kb_id, tenant_id=current_user.tenant_name, kind=_REINDEX_KIND
    )


@router.get(
    "/{knowledge_base_id}/refresh/{job_id}",
    response_model=KnowledgeBaseRefreshJobResponse,
    summary="Read durable knowledge-base refresh status",
    responses={
        status.HTTP_404_NOT_FOUND: {"model": KnowledgeBaseRefreshApiError},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": KnowledgeBaseRefreshApiError},
    },
)
async def get_knowledge_base_refresh_status(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    job_id: Annotated[UUID, Path(description="Durable refresh job ID")],
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> KnowledgeBaseRefreshJobResponse:
    """Return queued, processing, completed, failed, or cancelled job state."""
    kb_id = str(knowledge_base_id)
    kb = await get_authorized_kb_from_database(kb_id, current_user, request=request, write=False)
    job = await get_status(str(job_id))
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_job_error("refresh_not_found", "Refresh job not found"),
        )
    _validated_index_job(job, kb_id=kb_id, tenant_id=current_user.tenant_name, kind=_REFRESH_KIND)
    reconciled = await reconcile_refresh_finalization(kb, job_id=str(job_id), job_status=str(job.get("status") or ""))
    if reconciled:
        job = await get_status(str(job_id))
        if job is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=_job_error("refresh_job_missing", "Refresh job disappeared during finalization"),
            )
    return await _index_job_response(job, kb_id=kb_id, kind=_REFRESH_KIND)


@router.get(
    "/{knowledge_base_id}/reindex/{job_id}",
    response_model=KnowledgeBaseRefreshJobResponse,
    summary="Read durable knowledge-base reindex status",
    responses={
        status.HTTP_404_NOT_FOUND: {"model": KnowledgeBaseRefreshApiError},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": KnowledgeBaseRefreshApiError},
    },
)
async def get_knowledge_base_reindex_status(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    job_id: Annotated[UUID, Path(description="Durable reindex job ID")],
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> KnowledgeBaseRefreshJobResponse:
    """Return queued, processing, completed, failed, or cancelled job state."""
    kb_id = str(knowledge_base_id)
    await get_authorized_kb_from_database(kb_id, current_user, request=request, write=False)
    job = await get_status(str(job_id))
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_job_error("reindex_not_found", "Reindex job not found"),
        )
    _validated_index_job(job, kb_id=kb_id, tenant_id=current_user.tenant_name, kind=_REINDEX_KIND)
    # Per-document replacement has no finalization marker, so there is nothing
    # to reconcile here: a worker crash simply leaves the job retryable.
    return await _index_job_response(job, kb_id=kb_id, kind=_REINDEX_KIND)


@router.post(
    "/{knowledge_base_id}/documents/{document_id}/refresh", response_model=KnowledgeBaseDocumentRefreshResponse
)
async def refresh_single_document(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    document_id: Annotated[str, Path(description="Document ID to refresh")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> KnowledgeBaseDocumentRefreshResponse:
    """Refresh a single document in a database-backed knowledge base."""
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=request, write=True)

    if kb.vector_db_type != "pgvector":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Single document refresh only supported for PGVector knowledge bases",
        )

    if not kb._db_backed:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Knowledge base is not database-backed")

    doc_info = await kb.vector_db.get_document_info(document_id)
    if not doc_info:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Document '{document_id}' not found in knowledge base",
        )

    s3_key = doc_info.get("s3_key")
    if not s3_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Document '{document_id}' has no S3 key",
        )

    result = await kb.process_file_incrementally(s3_key, force_reprocess=False)
    return KnowledgeBaseDocumentRefreshResponse(
        message=f"Document '{document_id}' refresh completed",
        kb_name=kb.name,
        document_id=document_id,
        status=result["status"],
        chunk_count=result.get("chunk_count", 0),
        file_hash=result.get("file_hash"),
    )
