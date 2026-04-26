from fastapi import Depends, Path  # type: ignore

from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from app.endpoints.shared import MessageResponse
from framework.knowledge.kb_lifecycle import delete_kb_resources
from framework.middleware.auth0_middleware import Auth0User, get_current_user


@router.delete("/{id}", response_model=MessageResponse)
async def delete_knowledge_base(
    id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),  # noqa: ARG001 — auth gate (FastAPI dep injection)
):
    kb = await get_kb_from_database(id)
    # ``delete_kb_resources`` already logs the per-step outcomes; no extra
    # endpoint-level log needed.
    await delete_kb_resources(kb)
    return MessageResponse(message=f"Knowledge base '{id}' deleted successfully")
