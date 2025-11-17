from fastapi import Depends, HTTPException, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.middleware.auth0_middleware import Auth0User, get_optional_user
from framework.services import ServiceRegistry
from framework.utils.file_utils import get_file_metadata


@router.get("/{id}/files")
async def list_kb_files(
    id: str = Path(...),
    current_user: Auth0User | None = Depends(get_optional_user)
):
    try:
        kb = await get_kb_from_database(id)

        # Ensure KB is initialized
        if not kb._initialized:
            await kb.initialize()

        files_data: list[dict] = []
        
        # Use PGVector's list_documents for database-backed KBs
        if kb.vector_db_type == "pgvector":
            try:
                documents = await kb.vector_db.list_documents()
                s3_service = ServiceRegistry.get("s3_service")
                
                for doc in documents:
                    # Get filename from source_file
                    from pathlib import Path as PathLibPath
                    filename = PathLibPath(doc["source_file"]).name if doc["source_file"] else doc["document_id"]
                    
                    # Get file metadata from S3 if available
                    size_bytes = 0
                    size_mb = 0.0
                    # Extract file type from extension
                    suffix = PathLibPath(filename).suffix.lstrip(".")
                    file_type = suffix.upper() if suffix else "UNKNOWN"
                    
                    if s3_service and doc.get("s3_key"):
                        try:
                            s3_metadata = await s3_service.get_file_metadata(doc["s3_key"])
                            size_bytes = s3_metadata.get("size", 0)
                            size_mb = round(size_bytes / (1024 * 1024), 2)
                        except Exception as e:
                            logger.debug(f"Could not get S3 metadata for {doc['s3_key']}: {e}")
                    
                    files_data.append({
                        "filename": filename,
                        "filepath": doc["source_file"] or doc["document_id"],
                        "document_id": doc["document_id"],
                        "s3_key": doc.get("s3_key"),
                        "file_hash": doc.get("file_hash"),
                        "chunk_count": doc.get("chunk_count", 0),
                        "created_at": doc.get("created_at", "").isoformat() if doc.get("created_at") else None,
                        "last_modified": doc.get("updated_at", "").isoformat() if doc.get("updated_at") else None,
                        "processing_status": "processed",
                        "s3_status": "uploaded" if doc.get("s3_key") else "unknown",
                        "size_bytes": size_bytes,
                        "size_mb": size_mb,
                        "file_type": file_type,
                    })
            except Exception as e:
                logger.error(f"Error getting files from PGVector for KB '{id}': {e}")
                raise HTTPException(status_code=500, detail=f"Error retrieving files from database: {str(e)}")
        else:
            # Fallback to source_paths for FAISS/other KBs
            for file_path in kb.source_paths:
                try:
                    file_info = await get_file_metadata(file_path)

                    s3_status = "local_only"
                    s3_key = None
                    if ServiceRegistry.has("s3_service"):
                        try:
                            s3_service = ServiceRegistry.get("s3_service")
                            from pathlib import Path as PathLibPath

                            filename = PathLibPath(file_path).name
                            potential_s3_key = f"knowledge_bases/{kb.name}/{filename}"
                            if await s3_service.file_exists(potential_s3_key):
                                s3_status = "uploaded"
                                s3_key = potential_s3_key
                        except Exception:
                            s3_status = "unknown"
                    else:
                        s3_status = "s3_not_available"

                    files_data.append(
                        {
                            "filename": file_info["filename"],
                            "filepath": file_info["filepath"],
                            "size_bytes": file_info["size_bytes"],
                            "size_mb": file_info["size_mb"],
                            "file_type": file_info["file_type"],
                            "chunk_count": file_info.get("chunk_count"),
                            "last_modified": file_info["last_modified"],
                            "processing_status": file_info.get("processing_status", "unknown"),
                            "s3_status": s3_status,
                            "s3_key": s3_key,
                        }
                    )
                except Exception as e:
                    logger.warning(f"Could not get file info for '{file_path}': {e}")

        logger.info(f"Returning {len(files_data)} files for knowledge base '{id}'")
        return files_data
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing files for KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error listing files: {str(e)}") from e
