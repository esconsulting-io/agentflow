"""Knowledge Base Document Management Endpoints"""

import asyncio
import hashlib
import mimetypes
from pathlib import Path as PathLib
import uuid as _uuid

from fastapi import Depends, File, Form, Request, UploadFile, status
from pydantic import ValidationError

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.knowledge_bases import logger, router
from agentflow_core.app.endpoints.knowledge_bases.authorization import (
    KnowledgeBaseIdPath,
    get_authorized_kb_from_database,
)
from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBaseDocumentUploadResponse
from agentflow_core.app.endpoints.knowledge_bases.source_actions import SourceRetryTarget
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.batch.job_store import BatchJobAlreadyExists
from agentflow_core.batch.source_jobs import submit_uploaded_source_job
from agentflow_core.citations.document_source import FILE_SOURCE_TYPES
from agentflow_core.domain_errors import SourceGenerationConflict
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.source_files import SourceFileInput, SourceVersion
from agentflow_core.knowledge.upload_staging import save_uploaded_files, validate_uploaded_files
from agentflow_core.storage.s3_service import build_s3_key, get_s3_service
from agentflow_core.utils.async_tasks import await_cancellation_safe


def _rename_to_unique_name(file_path: str) -> str:
    """Rename a staged upload to a random name in the same directory and return the new path."""
    unique_path = PathLib(file_path).with_name(f"{_uuid.uuid4().hex}{PathLib(file_path).suffix}")
    PathLib(file_path).rename(unique_path)
    return str(unique_path)


def _checksum_and_size(file_path: str) -> tuple[str, int]:
    """SHA-256 and byte size of a staged upload."""
    with open(file_path, "rb") as original:
        checksum = hashlib.file_digest(original, "sha256").hexdigest()
    return checksum, PathLib(file_path).stat().st_size


def _unlink_staged_files(file_paths: list[str]) -> None:
    for file_path in file_paths:
        PathLib(file_path).unlink(missing_ok=True)


@router.post(
    "/{knowledge_base_id}/documents",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=KnowledgeBaseDocumentUploadResponse,
    responses=api_error_responses(400, 403, 404, 409, 422, 503),
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def upload_kb_documents(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    files: list[UploadFile] = File(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    replacement: str | None = Form(None),
) -> KnowledgeBaseDocumentUploadResponse:
    """Upload documents to an existing knowledge base.

    Files are saved to S3 and a background ingestion job is created.
    Poll GET /api/v1/batches/{job_id} for progress.
    """
    kb = await get_authorized_kb_from_database(
        str(knowledge_base_id), current_user, request=request, write=True, management=True
    )
    current_user = await get_execution_principal(request, current_user)

    if current_user.runtime_budget_context is None:
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            ErrorCode.SOURCE_UPLOAD_BUDGET_UNAVAILABLE,
            "Budget context is unavailable for document ingestion.",
        )

    if kb.source_type not in FILE_SOURCE_TYPES:
        raise ApiError(
            status.HTTP_400_BAD_REQUEST,
            ErrorCode.KNOWLEDGE_BASE_NOT_FILE_BACKED,
            "File updates require a file-backed PostgreSQL knowledge base.",
        )
    target = None
    if replacement is not None:
        try:
            parsed = SourceRetryTarget.model_validate_json(replacement)
            target = SourceVersion(document_id=parsed.document_id, generation=parsed.generation)
        except ValidationError as exc:
            raise ApiError(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                ErrorCode.INVALID_SOURCE_REPLACEMENT,
                "Use the exact retained source ID and generation.",
            ) from exc
        if len(files) != 1:
            raise ApiError(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                ErrorCode.INVALID_SOURCE_REPLACEMENT,
                "Choose exactly one replacement file.",
            )
    await validate_uploaded_files(files)
    s3_service = get_s3_service(current_user.tenant_name)
    saved_files = await save_uploaded_files(files, tenant=current_user.tenant_name, kb_id=kb.id)
    staged_keys: list[str] = []
    compensate = True
    try:
        for index, file_path in enumerate(saved_files):
            saved_files[index] = await asyncio.to_thread(_rename_to_unique_name, file_path)
        sources = []
        for file_path, upload in zip(saved_files, files, strict=True):
            key = build_s3_key("knowledge_bases", kb.id, PathLib(file_path).name)
            staged_keys.append(key)
            await s3_service.upload_kb_file(
                kb.id, file_path, original_filename=upload.filename, expected_kb_created_at=kb.created_at
            )
            checksum, size_bytes = await asyncio.to_thread(_checksum_and_size, file_path)
            sources.append(
                SourceFileInput(
                    document_id=str(_uuid.uuid4()),
                    object_key=key,
                    source_file=key,
                    original_filename=upload.filename,
                    media_type=mimetypes.guess_type(upload.filename or "")[0],
                    size_bytes=size_bytes,
                    checksum_sha256=checksum,
                )
            )
        # A cancelled request or a lost commit acknowledgement cannot prove
        # rollback. Preserve these exact objects if admission's outcome is unknown.
        compensate = False
        try:
            submission = await submit_uploaded_source_job(
                kb_id=_uuid.UUID(kb.id),
                sources=sources,
                replacement=target,
                user_id=current_user.user_id,
                tenant_id=current_user.tenant_name,
                budget_context=current_user.runtime_budget_context,
                denied_document_ids=tuple(runtime_denied_managed_file_document_ids(current_user, kb_id=kb.id)),
                denied_file_names=tuple(runtime_denied_managed_file_names(current_user)),
            )
        except (SourceGenerationConflict, BatchJobAlreadyExists, ValueError):
            compensate = True
            raise
    except (SourceGenerationConflict, BatchJobAlreadyExists) as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.SOURCE_UPLOAD_CONFLICT, str(exc)) from exc
    finally:
        try:
            if compensate and staged_keys:

                async def clean_rejected_objects() -> None:
                    try:
                        await s3_service.delete_kb_files(kb_id=kb.id, s3_keys=staged_keys)
                    except Exception as exc:  # noqa: BLE001 - preserve the admission failure; report cleanup separately
                        logger.warning(
                            f"Rejected source cleanup failed for KB {kb.id}: {type(exc).__name__}",
                            event="kb_documents.upload.rejected_cleanup_failed",
                            exc_info=True,
                        )

                await await_cancellation_safe(clean_rejected_objects())
        finally:
            await await_cancellation_safe(asyncio.to_thread(_unlink_staged_files, list(saved_files)))

    return KnowledgeBaseDocumentUploadResponse(
        kb_id=kb.id, job_id=submission.job_id, files_queued=len(submission.versions), status="queued"
    )
