from typing import Annotated

from fastapi import Depends, Request, Response, status

from app.api_errors import ApiError, api_error_responses
from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.api_errors import knowledge_base_api_errors
from app.endpoints.knowledge_bases.helpers import KnowledgeBaseIdPath, get_authorized_kb_from_database
from app.endpoints.shared import invalidate_tenant_runtime_caches
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.knowledge.kb_lifecycle import delete_kb_resources
from framework.services.agent_tool_requirements import RequiredToolError


@router.delete(
    "/{knowledge_base_id}",
    summary="Delete a knowledge base",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(403, 404, 409),
)
async def delete_knowledge_base(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> Response:
    with knowledge_base_api_errors(str(knowledge_base_id)):
        kb = await get_authorized_kb_from_database(
            str(knowledge_base_id), current_user, request=request, write=True, management=True
        )
    # ``delete_kb_resources`` already logs the per-step outcomes; no extra
    # endpoint-level log needed.
    try:
        await delete_kb_resources(kb)
    except RequiredToolError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, "knowledge_base_required_tool_conflict", str(exc)) from exc
    # The deletion dropped ``agent_knowledge_bases`` rows for every agent, so
    # cached agent trees across the tenant must be rebuilt.
    await invalidate_tenant_runtime_caches(tools=True, operation="knowledge base deletion")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
