from typing import Annotated

from fastapi import Depends, Path, Request  # type: ignore
from pydantic import TypeAdapter

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import (
    KnowledgeBaseIdPath,
    ensure_kb_connected,
    get_authorized_kb_from_database,
)
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseChunkResponse
from app.endpoints.knowledge_bases.serialization import document_to_chunk
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user

_CHUNK_RESPONSE = TypeAdapter(KnowledgeBaseChunkResponse)


@router.get("/{knowledge_base_id}/chunks/{chunk_id}", response_model=KnowledgeBaseChunkResponse)
async def get_chunk_details(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    chunk_id: Annotated[str, Path(description="The chunk id")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> KnowledgeBaseChunkResponse:
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=request)

    try:
        await ensure_kb_connected(kb)
        doc = await kb.vector_db.fetch_document_by_id(chunk_id)
        if doc is None:
            chunk_details = {
                "chunk_id": chunk_id,
                "kb_id": kb.id,
                "kb_name": kb.name,
                "status": "not_found",
                "message": f"Chunk with ID '{chunk_id}' not found in knowledge base '{kb.id}'",
            }
        else:
            chunk_details = document_to_chunk(
                doc,
                kb_id=kb.id,
                default_source_type=getattr(kb, "source_type", None),
            )
            chunk_details.update(
                {
                    "chunk_id": chunk_id,
                    "kb_id": kb.id,
                    "kb_name": kb.name,
                    "status": "found",
                }
            )
    except (RuntimeError, OSError) as e:
        logger.warning(f"Error retrieving chunk '{chunk_id}': {e}")
        chunk_details = {
            "chunk_id": chunk_id,
            "kb_id": kb.id,
            "kb_name": kb.name,
            "status": "error",
            "message": "Error retrieving chunk details",
        }

    logger.info(f"Retrieved details for chunk '{chunk_id}' from KB '{kb.id}'")
    return _CHUNK_RESPONSE.validate_python(chunk_details)
