from fastapi import HTTPException, Path  # type: ignore

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.services import ServiceRegistry
from framework.utils.file_utils import get_file_metadata

from . import logger, router


class FileInfoModel:  # lightweight schema mirroring FileInfo for response shape
    filename: str
    filepath: str
    size_bytes: int
    size_mb: float
    file_type: str
    chunk_count: int
    last_modified: str
    processing_status: str
    s3_status: str
    s3_key: str


@router.get("/{id}/files")
async def list_kb_files(id: str = Path(...)):
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(
                status_code=404, detail=f"Knowledge base '{id}' not found"
            )

        files_data: list[dict] = []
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
                        "processing_status": file_info.get(
                            "processing_status", "unknown"
                        ),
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
        raise HTTPException(status_code=500, detail=f"Error listing files: {str(e)}")
