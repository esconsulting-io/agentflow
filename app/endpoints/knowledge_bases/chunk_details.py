from fastapi import Depends, Path, Request  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import ensure_kb_connected, get_authorized_kb_from_database
from app.endpoints.knowledge_bases.serialization import document_to_chunk
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user


@router.get("/{id}/chunks/{chunk_id}")
async def get_chunk_details(
    request: Request,
    id: str = Path(...),
    chunk_id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    kb = await get_authorized_kb_from_database(id, current_user, request=request)

    try:
        await ensure_kb_connected(kb)
        doc = await kb.vector_db.fetch_document_by_id(chunk_id)
        if doc is None:
            chunk_details = {
                "chunk_id": chunk_id,
                "kb_id": kb.id,
                "kb_name": kb.name,
                "status": "not_found",
                "message": f"Chunk with ID '{chunk_id}' not found in knowledge base '{id}'",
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

    logger.info(f"Retrieved details for chunk '{chunk_id}' from KB '{id}'")
    return chunk_details
