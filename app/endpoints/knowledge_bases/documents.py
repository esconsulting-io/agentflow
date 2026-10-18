"""Knowledge Base Document Management Endpoints"""

import hashlib
import mimetypes
from pathlib import Path as PathLib
import uuid as _uuid

from fastapi import Depends, File, Form, HTTPException, Path, Request, UploadFile
from pydantic import ValidationError

from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseDocumentUploadResponse
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.batch.job_store import BatchJobAlreadyExists
from framework.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
    runtime_managed_file_is_enabled,
)
from framework.knowledge.source_files import SourceFileInput, SourceGenerationConflict, SourceVersion
from framework.knowledge.source_jobs import submit_uploaded_source_job
from framework.services.s3_service import build_s3_key, get_s3_service
from framework.utils.async_tasks import await_cancellation_safe


@router.get("/{id}/documents")
async def list_kb_documents(
    request: Request,
    id: str = Path(..., description="Knowledge base ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """List all documents in a knowledge base with their metadata."""
    kb = await get_authorized_kb_from_database(id, current_user, request=request)

    if kb.vector_db_type != "pgvector":
        return {
            "kb_id": id,
            "kb_name": kb.name,
            "vector_db_type": kb.vector_db_type,
            "documents": [],
            "message": "Document listing only supported for PGVector knowledge bases",
        }

    if not kb._initialized:
        await kb.initialize(load_source=False)

    documents = await kb.vector_db.list_documents()
    documents = [
        document
        for document in documents
        if runtime_managed_file_is_enabled(
            current_user,
            kb_id=str(kb.id),
            document_id=str(document.get("document_id") or document.get("source_file") or ""),
            resource_name=str(
                document.get("filename") or document.get("source_file") or document.get("document_id") or ""
            ),
        )
    ]

    return {
        "kb_id": id,
        "kb_name": kb.name,
        "vector_db_type": kb.vector_db_type,
        "total_documents": len(documents),
        "documents": documents,
    }


@router.post("/{id}/documents", status_code=202, response_model=KnowledgeBaseDocumentUploadResponse)
async def upload_kb_documents(
    request: Request,
    id: str = Path(..., description="Knowledge base ID"),
    files: list[UploadFile] = File(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    replacement: str | None = Form(None),
):
    """Upload documents to an existing knowledge base.

    Files are saved to S3 and a background ingestion job is created.
    Poll GET /api/v1/batches/{job_id} for progress.
    """
    kb = await get_authorized_kb_from_database(id, current_user, request=request, write=True, management=True)
    current_user = await get_execution_principal(request, current_user)

    from framework.utils.file_utils import save_uploaded_files, validate_uploaded_files

    if current_user.runtime_budget_context is None:
        raise HTTPException(status_code=503, detail="Budget context is unavailable for document ingestion.")

    if kb.source_type not in {"file", "pdf", "docx", "powerpoint", "excel"} or kb.vector_db_type != "pgvector":
        raise HTTPException(status_code=400, detail="File updates require a file-backed PostgreSQL knowledge base.")
    target = None
    if replacement is not None:
        from app.endpoints.knowledge_bases.source_actions import SourceRetryTarget

        try:
            parsed = SourceRetryTarget.model_validate_json(replacement)
            target = SourceVersion(document_id=parsed.document_id, generation=_uuid.UUID(parsed.generation))
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="Use the exact retained source ID and generation.") from exc
        if len(files) != 1:
            raise HTTPException(status_code=422, detail="Choose exactly one replacement file.")
    await validate_uploaded_files(files)
    s3_service = get_s3_service(current_user.tenant_name)
    saved_files = await save_uploaded_files(files, tenant=current_user.tenant_name, kb_id=kb.id)
    staged_keys: list[str] = []
    compensate = True
    try:
        for index, file_path in enumerate(saved_files):
            unique_path = PathLib(file_path).with_name(f"{_uuid.uuid4().hex}{PathLib(file_path).suffix}")
            PathLib(file_path).rename(unique_path)
            saved_files[index] = str(unique_path)
        sources = []
        for file_path, upload in zip(saved_files, files, strict=True):
            key = build_s3_key("knowledge_bases", kb.id, PathLib(file_path).name)
            staged_keys.append(key)
            await s3_service.upload_kb_file(kb.id, file_path, original_filename=upload.filename)
            with open(file_path, "rb") as original:
                checksum = hashlib.file_digest(original, "sha256").hexdigest()
            sources.append(
                SourceFileInput(
                    document_id=str(_uuid.uuid4()),
                    object_key=key,
                    source_file=key,
                    original_filename=upload.filename,
                    media_type=mimetypes.guess_type(upload.filename or "")[0],
                    size_bytes=PathLib(file_path).stat().st_size,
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
        raise HTTPException(status_code=409, detail={"code": "source_upload_conflict", "message": str(exc)}) from exc
    finally:
        try:
            if compensate and staged_keys:

                async def clean_rejected_objects() -> None:
                    try:
                        await s3_service.delete_kb_files(kb_id=kb.id, s3_keys=staged_keys)
                    except Exception as exc:  # noqa: BLE001 - preserve the admission failure; report cleanup separately
                        logger.warning(f"Rejected source cleanup failed for KB {kb.id}: {type(exc).__name__}")

                await await_cancellation_safe(clean_rejected_objects())
        finally:
            for file_path in saved_files:
                PathLib(file_path).unlink(missing_ok=True)

    return {
        "kb_id": kb.id,
        "job_id": submission.job_id,
        "files_queued": len(submission.versions),
        "status": "queued",
    }
