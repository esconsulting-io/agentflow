import asyncio

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, HTTPException, Request  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.file_metadata import (
    derive_document_file_type,
    derive_document_viewer_media_type,
    first_document_metadata_int,
    get_document_filename,
    resolve_document_size_bytes,
)
from app.endpoints.knowledge_bases.helpers import (
    KnowledgeBaseIdPath,
    ensure_kb_connected,
    get_authorized_kb_from_database,
)
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseDocumentResponse
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.execution.scoped_runtime import runtime_managed_file_is_enabled
from framework.knowledge.document_source import (
    build_knowledge_base_viewer_locator,
    document_viewer_is_addressable,
    resolve_document_source_type,
)
from framework.services.s3_service import get_s3_service, is_s3_object_missing_error


async def _get_s3_file_size(
    *,
    s3_service,
    s3_key: str | None,
    persisted_size_bytes: int | None,
    semaphore: asyncio.Semaphore,
) -> tuple[int | None, str]:
    if not s3_key:
        return None, "processed"
    if persisted_size_bytes is not None:
        return persisted_size_bytes, "uploaded"
    async with semaphore:
        try:
            s3_metadata = await s3_service.get_file_metadata(s3_key)
            return int(s3_metadata.get("size", 0) or 0), "uploaded"
        except (BotoCoreError, ClientError, ConnectionError, TimeoutError, OSError) as e:
            s3_status = "missing" if is_s3_object_missing_error(e) else "unavailable"
            logger.debug(f"Could not get S3 metadata for {s3_key}: {e}")
            return None, s3_status


@router.get("/{knowledge_base_id}/files", response_model=list[KnowledgeBaseDocumentResponse])
async def list_kb_files(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=request)

    # Only pgvector KBs are creatable or loadable; a different persisted type
    # is a corrupt row and must fail loudly instead of returning an empty list.
    if kb.vector_db_type != "pgvector":
        raise HTTPException(
            status_code=500,
            detail=f"Knowledge base '{knowledge_base_id}' has unsupported vector_db_type '{kb.vector_db_type}'.",
        )
    await ensure_kb_connected(kb)

    files_data: list[dict] = []
    default_source_type = kb.source_type
    documents = await kb.vector_db.list_documents()
    documents = [
        doc
        for doc in documents
        if runtime_managed_file_is_enabled(
            current_user,
            kb_id=str(kb.id),
            document_id=str(doc.get("document_id") or doc.get("source_file") or get_document_filename(doc)),
            resource_name=get_document_filename(doc),
        )
    ]
    s3_service = get_s3_service(current_user.tenant_name)
    s3_semaphore = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)
    s3_results = await asyncio.gather(
        *(
            _get_s3_file_size(
                s3_service=s3_service,
                s3_key=doc.get("s3_key"),
                persisted_size_bytes=first_document_metadata_int(
                    doc,
                    "metadata_file_size",
                    "file_size",
                    allow_zero=False,
                ),
                semaphore=s3_semaphore,
            )
            for doc in documents
        )
    )

    for doc, (s3_size_bytes, s3_status) in zip(documents, s3_results, strict=True):
        filename = get_document_filename(doc)
        size_bytes = resolve_document_size_bytes(doc, s3_size_bytes=s3_size_bytes)
        size_mb = round(size_bytes / (1024 * 1024), 2)
        filepath = str(doc.get("source_file") or doc.get("document_id") or filename)
        document_id = str(doc.get("document_id") or filepath)
        document_metadata = {**doc, "source_file": filepath, "document_id": document_id}
        source_type = resolve_document_source_type(
            document_metadata,
            default_source_type=default_source_type,
        )
        file_type = derive_document_file_type(
            filename,
            document_metadata,
            default_source_type=default_source_type,
        )
        media_type = derive_document_viewer_media_type(
            filename,
            document_metadata,
            default_source_type=default_source_type,
        )

        # Ensure last_modified is never null - use created_at as fallback, then empty string
        last_modified = ""
        if doc.get("updated_at"):
            last_modified = doc["updated_at"].isoformat()
        elif doc.get("created_at"):
            last_modified = doc["created_at"].isoformat()

        file_data = {
            "filename": filename,
            "display_name": filename,
            "filepath": filepath,
            "document_id": document_id,
            "s3_key": doc.get("s3_key"),
            "file_hash": doc.get("file_hash"),
            "chunk_count": doc.get("chunk_count", 0),
            "created_at": doc["created_at"].isoformat() if doc.get("created_at") else "",
            "last_modified": last_modified,
            "processing_status": "processed",
            "s3_status": s3_status,
            "size_bytes": size_bytes,
            "size_mb": size_mb,
            "file_type": file_type,
            "media_type": media_type,
        }
        if document_viewer_is_addressable(
            document_metadata,
            default_source_type=default_source_type,
        ):
            file_data["viewer_locator"] = build_knowledge_base_viewer_locator(str(kb.id), document_id)
        if source_type:
            file_data["source_type"] = source_type
        files_data.append(file_data)

    logger.info(f"Returning {len(files_data)} files for knowledge base '{knowledge_base_id}'")
    return files_data
