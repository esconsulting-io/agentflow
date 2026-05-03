"""Knowledge Base Document Management Endpoints"""

from pathlib import Path as PathLib
import uuid as _uuid

from fastapi import Depends, File, HTTPException, Path, UploadFile

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseDocumentUploadResponse
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.services.s3_service import get_s3_service


def _remove_deleted_document_source_path(
    source_paths: list[str],
    doc_info: dict,
    document_id: str,
) -> list[str]:
    """Remove only the persisted source path tied to a deleted document."""
    exact_refs = {document_id, str(doc_info.get("source_file") or ""), str(doc_info.get("s3_key") or "")}
    exact_refs.discard("")

    exact_filtered = [path for path in source_paths if path not in exact_refs]
    if len(exact_filtered) != len(source_paths):
        return exact_filtered

    basename_refs = {PathLib(ref).name for ref in exact_refs if PathLib(ref).name}
    basename_matches = [path for path in source_paths if PathLib(path).name in basename_refs]
    if len(basename_matches) == 1:
        match = basename_matches[0]
        return [path for path in source_paths if path != match]
    if len(basename_matches) > 1:
        logger.warning(
            f"Not removing source path for deleted document '{document_id}' because basename "
            f"matches {len(basename_matches)} persisted source paths."
        )
    return source_paths


@router.get("/{id}/documents")
async def list_kb_documents(
    id: str = Path(..., description="Knowledge base ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """List all documents in a knowledge base with their metadata."""
    kb = await get_authorized_kb_from_database(id, current_user)

    if kb.vector_db_type != "pgvector":
        return {
            "kb_id": id,
            "kb_name": kb.name,
            "vector_db_type": kb.vector_db_type,
            "documents": [],
            "message": "Document listing only supported for PGVector knowledge bases",
        }

    if not kb._initialized:
        await kb.initialize()

    try:
        documents = await kb.vector_db.list_documents()

        return {
            "kb_id": id,
            "kb_name": kb.name,
            "vector_db_type": kb.vector_db_type,
            "total_documents": len(documents),
            "documents": documents,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing documents for KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.delete("/{id}/documents/{document_id}")
async def delete_kb_document(
    id: str = Path(..., description="Knowledge base ID"),
    document_id: str = Path(..., description="Document ID to delete"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Delete a specific document from a knowledge base.

    Removes all chunks for the document. For PGVector KBs, also deletes
    from S3 if possible.
    """
    kb = await get_authorized_kb_from_database(id, current_user, write=True)

    if kb.vector_db_type != "pgvector":
        raise HTTPException(status_code=400, detail="Document deletion only supported for PGVector knowledge bases")

    if not kb._initialized:
        await kb.initialize()

    doc_info = await kb.vector_db.get_document_info(document_id)
    if not doc_info:
        raise HTTPException(status_code=404, detail=f"Document '{document_id}' not found in knowledge base")

    # Delete chunks from database
    deleted_count = await kb.vector_db.delete_document_chunks(document_id)

    # Try to delete from S3 if S3 key exists
    s3_deleted = False
    s3_key = doc_info.get("s3_key")
    if s3_key:
        try:
            s3_service = get_s3_service(current_user.tenant_name)
            s3_deleted = await s3_service.delete_file(s3_key)
            logger.info(f"Deleted S3 file: {s3_key}")
        except OSError as e:
            logger.warning(f"Failed to delete S3 file {s3_key}: {e}")

    kb.source_paths = _remove_deleted_document_source_path(kb.source_paths, doc_info, document_id)
    if kb._db_backed:
        await kb.save_to_database()

    return {
        "message": f"Document '{document_id}' deleted",
        "kb_id": id,
        "document_id": document_id,
        "chunks_deleted": deleted_count,
        "s3_deleted": s3_deleted,
        "s3_key": s3_key,
    }


@router.post("/{id}/documents", status_code=202, response_model=KnowledgeBaseDocumentUploadResponse)
async def upload_kb_documents(
    id: str = Path(..., description="Knowledge base ID"),
    files: list[UploadFile] = File(...),
    current_user: Auth0User = Depends(get_current_user),
):
    """Upload documents to an existing knowledge base.

    Files are saved to S3 and a background ingestion job is created.
    Poll GET /api/v1/batches/{job_id} for progress.
    """
    kb = await get_authorized_kb_from_database(id, current_user, write=True)

    from framework.utils.file_utils import save_uploaded_files, validate_uploaded_files

    await validate_uploaded_files(files)
    saved_files = await save_uploaded_files(files, kb.name)

    s3_service = get_s3_service(current_user.tenant_name)
    s3_keys: list[str] = []
    for file_path in saved_files:
        s3_key, _etag = await s3_service.upload_kb_file(
            kb_id=kb.id, local_file_path=file_path, original_filename=PathLib(file_path).name
        )
        s3_keys.append(s3_key)

    job_id = f"kb_ingest_{_uuid.uuid4().hex[:12]}"

    from framework.batch.job_store import JobMetadata, create_job
    from framework.database.connection import get_current_tenant

    await create_job(
        job_id=job_id,
        user_id=current_user.auth0_user_id,
        items=[{"s3_key": key} for key in s3_keys],
        metadata=JobMetadata(
            operation="kb_ingest",
            config={"kb_id": kb.id, "s3_keys": s3_keys},
            tenant_id=get_current_tenant(),
        ),
    )

    logger.info(f"Created KB ingest job {job_id} for KB '{kb.name}' with {len(s3_keys)} files")

    return {
        "kb_id": kb.id,
        "job_id": job_id,
        "files_queued": len(s3_keys),
        "status": "processing",
    }
