from typing import Annotated

from fastapi import Depends, Path, Request, status

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.endpoints.knowledge_bases import router
from agentflow_core.app.endpoints.knowledge_bases.authorization import (
    KnowledgeBaseIdPath,
    get_authorized_kb_from_database,
)
from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBaseChunkResponse
from agentflow_core.app.endpoints.knowledge_bases.serialization import document_to_chunk
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal


@router.get(
    "/{knowledge_base_id}/chunks/{chunk_id}",
    response_model=KnowledgeBaseChunkResponse,
    responses=api_error_responses(403, 404),
)
async def get_chunk_details(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    chunk_id: Annotated[str, Path(description="The chunk id")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> KnowledgeBaseChunkResponse:
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=request)
    doc = await kb.vector_db.fetch_document_by_id(chunk_id)
    if doc is None:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.KNOWLEDGE_BASE_CHUNK_NOT_FOUND,
            f"Chunk '{chunk_id}' not found in knowledge base '{kb.id}'.",
            {"knowledge_base_id": kb.id, "chunk_id": chunk_id},
        )
    return KnowledgeBaseChunkResponse.model_validate(
        {
            **document_to_chunk(doc, kb_id=kb.id, default_source_type=kb.source_type),
            "chunk_id": chunk_id,
            "kb_id": kb.id,
            "kb_name": kb.name,
        }
    )
