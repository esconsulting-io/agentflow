import asyncio
from pathlib import Path as PathLibPath

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.file_metadata import (
    derive_document_file_type,
    derive_document_viewer_media_type,
    first_document_metadata_int,
    get_document_filename,
    resolve_document_size_bytes,
)
from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseDocumentResponse
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.knowledge.document_source import (
    build_knowledge_base_viewer_locator,
    document_viewer_is_addressable,
    resolve_document_source_type,
)
from framework.services.s3_service import get_s3_service, is_s3_object_missing_error
from framework.utils.file_utils import get_file_metadata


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


@router.get("/{id}/files", response_model=list[KnowledgeBaseDocumentResponse])
async def list_kb_files(id: str = Path(...), current_user: AuthenticatedPrincipal = Depends(get_current_user)):
    kb = await get_authorized_kb_from_database(id, current_user)

    # Ensure KB is initialized
    if not kb._initialized:
        await kb.initialize()

    files_data: list[dict] = []

    # Use PGVector's list_documents for database-backed KBs
    if kb.vector_db_type == "pgvector":
        documents = await kb.vector_db.list_documents()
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
                default_source_type=getattr(kb, "source_type", None),
            )
            file_type = derive_document_file_type(
                filename,
                document_metadata,
                default_source_type=getattr(kb, "source_type", None),
            )
            media_type = derive_document_viewer_media_type(
                filename,
                document_metadata,
                default_source_type=getattr(kb, "source_type", None),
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
                "created_at": doc.get("created_at", "").isoformat() if doc.get("created_at") else "",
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
                default_source_type=getattr(kb, "source_type", None),
            ):
                file_data["viewer_locator"] = build_knowledge_base_viewer_locator(
                    str(getattr(kb, "id", id)), document_id
                )
            if source_type:
                file_data["source_type"] = source_type
            files_data.append(file_data)
    else:
        # Fallback to source_paths for FAISS/other KBs
        s3_service = get_s3_service(current_user.tenant_name)
        for file_path in kb.source_paths:
            try:
                file_info = await get_file_metadata(file_path)

                s3_status = "local_only"
                s3_key = None
                try:
                    filename = PathLibPath(file_path).name
                    potential_s3_key = f"knowledge_bases/{kb.name}/{filename}"
                    if await s3_service.file_exists(potential_s3_key):
                        s3_status = "uploaded"
                        s3_key = potential_s3_key
                except OSError:
                    s3_status = "unknown"

                document_id = str(file_info.get("document_id") or file_info["filepath"])
                size_bytes = file_info.get("size_bytes", 0)
                document_metadata = {
                    **file_info,
                    "source_file": file_info["filepath"],
                    "document_id": document_id,
                    "s3_key": s3_key,
                }
                filename = get_document_filename(document_metadata)
                source_type = resolve_document_source_type(
                    document_metadata,
                    default_source_type=getattr(kb, "source_type", None),
                )
                viewer_locator = (
                    build_knowledge_base_viewer_locator(str(getattr(kb, "id", id)), document_id)
                    if document_viewer_is_addressable(
                        document_metadata,
                        default_source_type=getattr(kb, "source_type", None),
                    )
                    else None
                )
                file_data = {
                    "filename": filename,
                    "display_name": filename,
                    "filepath": file_info["filepath"],
                    "document_id": document_id,
                    "size_bytes": size_bytes,
                    "size_mb": file_info.get("size_mb", 0.0),
                    "file_type": derive_document_file_type(
                        filename,
                        document_metadata,
                        default_source_type=getattr(kb, "source_type", None),
                    ),
                    "media_type": derive_document_viewer_media_type(
                        filename,
                        document_metadata,
                        default_source_type=getattr(kb, "source_type", None),
                    ),
                    "chunk_count": file_info.get("chunk_count", 0) or 0,
                    "last_modified": file_info.get("last_modified") or "",
                    "processing_status": file_info.get("processing_status") or "processed",
                    "s3_status": s3_status,
                    "s3_key": s3_key,
                }
                if viewer_locator is not None:
                    file_data["viewer_locator"] = viewer_locator
                if source_type:
                    file_data["source_type"] = source_type
                files_data.append(file_data)
            except OSError as e:
                logger.warning(f"Could not get file info for '{file_path}': {e}")

    logger.info(f"Returning {len(files_data)} files for knowledge base '{id}'")
    return files_data
