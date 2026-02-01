from fastapi import Depends, HTTPException, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.middleware.auth0_middleware import Auth0User, get_current_user


@router.get("/{id}/summary")
async def get_kb_content_summary(
    id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    kb = await get_kb_from_database(id)

    stats = await kb.get_stats()
    files_data: list[dict] = []
    for file_path in kb.source_paths:
        try:
            from framework.utils.file_utils import get_file_metadata

            file_info = await get_file_metadata(file_path)
            files_data.append(file_info)
        except Exception as e:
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
        "last_analyzed": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
    }
    logger.info(f"Generated content summary for knowledge base '{id}'")
    return summary
