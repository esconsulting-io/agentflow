from datetime import datetime, timezone

from fastapi import Depends, Path, Request  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.utils.file_utils import get_file_metadata


@router.get("/{id}/summary")
async def get_kb_content_summary(
    request: Request = None,
    id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    kb = await get_authorized_kb_from_database(id, current_user, request=request)

    stats = await kb.get_stats()
    files_data: list[dict] = []
    for file_path in kb.source_paths:
        try:
            files_data.append(get_file_metadata(file_path))
        except OSError as e:
            logger.warning(f"Could not get file info for '{file_path}': {e}")

    summary = {
        "kb_name": id,
        "status": stats.get("status", "unknown"),
        "files": {file_data["filename"]: file_data for file_data in files_data},
        "content_stats": {
            "total_documents": stats.get("total_documents", 0),
            "total_chunks": stats.get("total_chunks", 0),
            "avg_chunk_size": stats.get("avg_chunk_size", 0),
            "index_size_mb": stats.get("index_size_mb", 0.0),
        },
        "search_capabilities": {
            "search_types": ["semantic", "keyword", "hybrid"],
            "supports_metadata_filtering": True,
            "supports_reranking": bool(kb.reranker_model),
            "supports_contextual_retrieval": bool(kb.contextual_model),
            "supports_multi_vector": bool(kb.multi_vector_fields),
        },
        "last_analyzed": datetime.now(timezone.utc).isoformat(),
    }
    logger.info(f"Generated content summary for knowledge base '{id}'")
    return summary
