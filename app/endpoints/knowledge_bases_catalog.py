"""
Per-agent knowledge base assignment + scoped search endpoints.

Mirrors ``app/endpoints/skills.py`` and ``app/endpoints/artifact_types.py``
(list / attach / detach). Adds the agent-scoped search route since KB has
content semantics skills/artifacts don't.

Catalog CRUD + content operations (upload, refresh, document management,
unscoped search) live under ``/knowledge-bases/*`` in
``app/endpoints/knowledge_bases/``.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request

from app.endpoints.knowledge_bases.catalog_read import read_catalog_rows
from app.endpoints.knowledge_bases.helpers import (
    get_authorized_kb_from_database,
    knowledge_base_assignment_authorizer,
    resolve_history_for_rewrite,
)
from app.endpoints.knowledge_bases.scope_context import (
    resolve_knowledge_base_scope_context,
    scope_context_allows_knowledge_base,
)
from app.endpoints.knowledge_bases.serialization import search_documents_payload
from app.endpoints.principal_guards import is_tenant_admin_user_principal, require_tenant_admin_principal
from app.endpoints.shared import (
    MessageResponse,
    attach_agent_resource_with_required_tools,
    detach_agent_resource,
    get_agent_by_id,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from app.schemas.knowledge_bases import AgentKBSearchRequest as KBSearchRequest
from framework.database.connection import get_database
from framework.execution.scoped_runtime import runtime_resource_decisions, runtime_resource_is_enabled
from framework.knowledge.search_contract import score_kind_for_search
from framework.knowledge_bases import KnowledgeBase, list_knowledge_bases
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.services.agent_catalog_service import agent_metadata_read_session, get_active_agent_catalog_entry

router = APIRouter(tags=["knowledge-bases"])

_AGENT_KB_ADMIN_DETAIL = "Tenant admin permission required to manage agent knowledge base assignments."


def _kb_to_dict(kb: KnowledgeBase) -> dict:
    return {"id": kb.id, "name": kb.name, "description": kb.description, "available": kb.available}


def _require_runtime_kb_access(kb: KnowledgeBase, current_user: AuthenticatedPrincipal) -> None:
    if not runtime_resource_is_enabled(
        current_user,
        resource_type="knowledge_base",
        resource_name=kb.name,
        resource_id=kb.id,
    ):
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb.id}' not found")


async def _require_agent_kb_admin(current_user: AuthenticatedPrincipal) -> None:
    await require_tenant_admin_principal(
        current_user,
        detail=_AGENT_KB_ADMIN_DETAIL,
    )


async def _is_agent_kb_admin(current_user: AuthenticatedPrincipal) -> bool:
    return await is_tenant_admin_user_principal(current_user, detail=_AGENT_KB_ADMIN_DETAIL)


def _require_agent_db_id(agent, agent_label: str) -> str:
    agent_db_id = getattr(agent, "_db_agent_id", None)
    if not agent_db_id:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_label}' has no database record")
    return str(agent_db_id)


@router.get(
    "/agents/{id}/knowledge-bases",
    summary="List Agent Knowledge Bases",
    description="List readable attached knowledge bases with original-file and published-chunk counts.",
)
async def get_agent_knowledge_bases(
    request: Request,
    id: Annotated[str, Path(description="The agent ID")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    include_unavailable: Annotated[
        bool, Query(description="Include assigned knowledge bases that are globally unavailable")
    ] = False,
) -> list[dict[str, Any]]:
    if include_unavailable:
        await _require_agent_kb_admin(current_user)
    include_private = await _is_agent_kb_admin(current_user)
    db = await get_database()
    async with agent_metadata_read_session(db, agent_id=id) as session:
        agent = await get_active_agent_catalog_entry(id, session=session)
        agent_db_id = _require_agent_db_id(agent, id)
        kbs = await list_knowledge_bases(
            db=db,
            agent_id=agent_db_id,
            user_id=current_user.user_id,
            include_private=include_private,
            enforce_read_policy=True,
            include_unavailable=include_unavailable,
            session=session,
        )
    scope_context = await resolve_knowledge_base_scope_context(request, current_user)
    visible: list[dict] = []
    for kb in kbs:
        if not runtime_resource_is_enabled(
            current_user,
            resource_type="knowledge_base",
            resource_name=kb.name,
            resource_id=kb.id,
        ):
            continue
        if not await scope_context_allows_knowledge_base(scope_context, kb, manage=False):
            continue
        visible.append(_kb_to_dict(kb))
    if not visible:
        return []
    denied_files = [
        identifier
        for (kind, identifier), decision in runtime_resource_decisions(current_user).items()
        if kind == "managed_file" and decision.enabled is False
    ]
    async with db.async_session_factory() as session:
        rows = await read_catalog_rows(
            session,
            where_clause="WHERE k.id::text = ANY(CAST(:kb_ids AS text[]))",
            params={
                "kb_ids": [kb["id"] for kb in visible],
                "limit": len(visible),
                "offset": 0,
                "denied_files": denied_files,
            },
        )
    counts_by_id = {row["id"]: row for row in rows}
    return [
        {**kb, "file_count": counts["file_count"], "chunk_count": counts["chunk_count"]}
        for kb in visible
        if (counts := counts_by_id.get(kb["id"])) is not None
    ]


@router.post(
    "/agents/{id}/knowledge-bases/{knowledge_base_id}",
    summary="Attach Knowledge Base to Agent",
    response_model=MessageResponse,
)
async def attach_knowledge_base_to_agent(
    request: Request,
    id: str = Path(..., description="The agent ID"),
    knowledge_base_id: str = Path(..., description="Knowledge base ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_agent_kb_admin(current_user)
    agent = await get_agent_by_id(id)
    agent_db_id = _require_agent_db_id(agent, id)
    db = await get_database()
    kb = await get_authorized_kb_from_database(
        knowledge_base_id,
        current_user,
        request=request,
        write=True,
        require_available=True,
    )
    _require_runtime_kb_access(kb, current_user)
    authorize_kb_assignment = await knowledge_base_assignment_authorizer(request, current_user)
    await attach_agent_resource_with_required_tools(
        db,
        agent_db_id,
        resource_type="knowledge_base",
        resource_id=knowledge_base_id,
        authorize_kb_assignment=authorize_kb_assignment,
        operation="knowledge base attachment",
    )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Knowledge base '{knowledge_base_id}' attached to agent '{id}'")


@router.delete(
    "/agents/{id}/knowledge-bases/{knowledge_base_id}",
    summary="Detach Knowledge Base from Agent",
    response_model=MessageResponse,
)
async def detach_knowledge_base_from_agent(
    request: Request,
    id: str = Path(..., description="The agent ID"),
    knowledge_base_id: str = Path(..., description="Knowledge base ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_agent_kb_admin(current_user)
    agent = await get_agent_by_id(id)
    agent_db_id = _require_agent_db_id(agent, id)
    db = await get_database()
    kb = await get_authorized_kb_from_database(
        knowledge_base_id,
        current_user,
        request=request,
        write=True,
    )
    _require_runtime_kb_access(kb, current_user)
    await detach_agent_resource(
        agent_db_id,
        unassign=lambda: db.unassign_knowledge_base(agent_db_id, knowledge_base_id),
        not_assigned_detail=f"Knowledge base '{knowledge_base_id}' not assigned to agent '{id}'",
        operation="knowledge base detachment",
    )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Knowledge base '{knowledge_base_id}' detached from agent '{id}'")


@router.post(
    "/agents/{id}/knowledge-bases/{knowledge_base_id}/search",
    summary="Search a Knowledge Base scoped to an Agent",
)
async def search_agent_knowledge_base(
    http_request: Request,
    request: KBSearchRequest,
    id: str = Path(..., description="The agent ID"),
    knowledge_base_id: str = Path(..., description="Knowledge base ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    agent = await get_agent_by_id(id)
    agent_db_id = _require_agent_db_id(agent, id)
    db = await get_database()
    assigned = await db.get_knowledge_bases(agent_db_id)
    if knowledge_base_id not in assigned:
        raise HTTPException(
            status_code=403,
            detail=f"Agent does not have access to knowledge base '{knowledge_base_id}'",
        )

    kb = await get_authorized_kb_from_database(
        knowledge_base_id,
        current_user,
        request=http_request,
        require_available=True,
    )
    history = await resolve_history_for_rewrite(
        conversation_id=request.conversation_id,
        enable_query_rewrite=bool(request.enable_query_rewrite),
        user_id=current_user.user_id,
    )
    params = request.to_search_params(conversation_history=history)
    docs = await kb.search(query=params.query, params=params)
    # Same identity/scoring args as /knowledge-bases/{id}/search so results
    # carry citation_id/source/viewer_locator regardless of entry point.
    documents = search_documents_payload(
        docs,
        kb_id=kb.id,
        score_kind=score_kind_for_search(request.search_type),
        default_source_type=getattr(kb, "source_type", None),
    )
    return {
        "agent_id": id,
        "knowledge_base_id": knowledge_base_id,
        "query": request.query,
        "documents": documents,
        "total_results": len(documents),
    }
