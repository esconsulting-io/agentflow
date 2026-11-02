from fastapi import Depends, HTTPException, Path, Request  # type: ignore

from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.helpers import get_authorized_kb_for_deletion
from app.endpoints.shared import MessageResponse, invalidate_tenant_runtime_caches
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.knowledge.kb_lifecycle import delete_kb_resources
from framework.services.agent_tool_requirements import RequiredToolError


@router.delete("/{id}", response_model=MessageResponse)
async def delete_knowledge_base(
    request: Request,
    id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    kb = await get_authorized_kb_for_deletion(id, current_user, request=request)
    # ``delete_kb_resources`` already logs the per-step outcomes; no extra
    # endpoint-level log needed.
    try:
        await delete_kb_resources(kb)
    except RequiredToolError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # The deletion dropped ``agent_knowledge_bases`` rows for every agent, so
    # cached agent trees across the tenant must be rebuilt.
    await invalidate_tenant_runtime_caches(tools=True, operation="knowledge base deletion")
    return MessageResponse(message=f"Knowledge base '{id}' deleted successfully")
