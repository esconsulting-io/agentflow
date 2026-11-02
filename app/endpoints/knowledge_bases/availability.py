from uuid import UUID

from fastapi import Depends, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import invalidate_tenant_runtime_caches
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import get_database
from framework.knowledge import kb_registry
from framework.knowledge.exceptions import KnowledgeBaseQuarantinedError
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.services.agent_tool_requirements import RequiredToolError


class KnowledgeBaseAvailabilityUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    available: bool = Field(strict=True)


@router.patch("/{id}/availability", summary="Set Knowledge Base Availability")
async def update_knowledge_base_availability(
    http_request: Request,
    request: KnowledgeBaseAvailabilityUpdate,
    id: UUID = Path(..., description="Knowledge base ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required to change knowledge base availability.",
    )
    knowledge_base_id = str(id)
    await get_authorized_kb_from_database(
        knowledge_base_id,
        current_user,
        request=http_request,
        write=True,
        management=True,
    )
    db = await get_database()
    try:
        row = await db.set_db_knowledge_base_available(knowledge_base_id, request.available)
    except KnowledgeBaseQuarantinedError as exc:
        raise HTTPException(
            status_code=409,
            detail="Knowledge base is quarantined and requires reviewed ownership recovery before enablement.",
        ) from exc
    except RequiredToolError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not row:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{knowledge_base_id}' not found")

    row.pop("changed")
    # Always repair caches on a successful retry. A prior request may have
    # committed the value and lost its response before invalidation completed.
    await kb_registry.evict(str(row["id"]), str(row["name"]))
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(
        tools=True,
        operation="knowledge base availability update",
    )
    return row
