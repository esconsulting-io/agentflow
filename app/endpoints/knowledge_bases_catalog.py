"""Agent knowledge base assignment: ``GET /agents/{agent_id}/knowledge-bases`` and ``PUT`` / ``DELETE`` of one KB.

Built with ``agent_assignment_router`` like skills, artifact types and guardrails. KB authority depends on the selected
owner scope in the request headers, so the spec is ``request_scoped``. Catalog CRUD and content operations live under
``/knowledge-bases/*`` in ``app/endpoints/knowledge_bases/``.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import ApiError
from app.endpoints.agent_assignment_routes import AgentAssignmentSpec, agent_assignment_router
from app.endpoints.knowledge_bases.api_errors import knowledge_base_api_errors, require_knowledge_base_admin
from app.endpoints.knowledge_bases.catalog_read import read_catalog_rows
from app.endpoints.knowledge_bases.helpers import (
    get_authorized_kb_from_database,
    knowledge_base_assignment_authorizer,
    knowledge_base_owner_scope_path,
)
from app.endpoints.knowledge_bases.list_get import knowledge_base_summaries
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseSummary
from app.endpoints.knowledge_bases.scope_context import (
    resolve_knowledge_base_scope_context,
    scope_context_allows_knowledge_base,
)
from app.endpoints.principal_guards import is_tenant_admin_user_principal
from app.endpoints.shared import invalidate_agent_resource_runtime_cache
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database.connection import get_database
from framework.execution.scoped_runtime import runtime_resource_decisions, runtime_resource_is_enabled
from framework.knowledge_bases import list_knowledge_bases
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.services.agent_resource_tool_requirements import attach_agent_resource_with_required_tools
from framework.services.agent_tool_requirements import RequiredResourceError
from framework.services.catalog_agent_associations import AgentRef

_AGENT_KB_ADMIN_DETAIL = "Tenant admin permission required to manage agent knowledge base assignments."


async def _authorize_assignment_read(current_user: AuthenticatedPrincipal, include_unavailable: bool) -> None:
    if include_unavailable:
        await require_knowledge_base_admin(current_user, _AGENT_KB_ADMIN_DETAIL)


async def _authorize_assignment_write(current_user: AuthenticatedPrincipal) -> None:
    await require_knowledge_base_admin(current_user, _AGENT_KB_ADMIN_DETAIL)


async def _summaries(
    kb_ids: list[str],
    *,
    request: Request,
    current_user: AuthenticatedPrincipal,
    is_tenant_admin: bool,
    session: AsyncSession | None = None,
) -> list[KnowledgeBaseSummary]:
    """Summaries of already-authorized KBs, in ``kb_ids`` order."""
    with knowledge_base_api_errors():
        owner_scope_path = await knowledge_base_owner_scope_path(request, current_user)
    denied_files = [
        identifier
        for (kind, identifier), decision in runtime_resource_decisions(current_user).items()
        if kind == "managed_file" and decision.enabled is False
    ]
    params: dict[str, object] = {"kb_ids": kb_ids, "limit": len(kb_ids), "offset": 0, "denied_files": denied_files}
    where_clause = "WHERE k.id::text = ANY(CAST(:kb_ids AS text[]))"
    if session is None:
        async with (await get_database()).async_session_factory() as owned_session:
            rows = await read_catalog_rows(owned_session, where_clause=where_clause, params=params)
    else:
        rows = await read_catalog_rows(session, where_clause=where_clause, params=params)
    rows_by_id = {row["id"]: row for row in rows}
    return await knowledge_base_summaries(
        [rows_by_id[kb_id] for kb_id in kb_ids if kb_id in rows_by_id],
        owner_scope_path=owner_scope_path,
        current_user=current_user,
        is_tenant_admin=is_tenant_admin,
    )


async def _list_agent_knowledge_bases(
    agent: AgentRef,
    current_user: AuthenticatedPrincipal,
    include_unavailable: bool,
    session: AsyncSession,
    *,
    request: Request,
) -> list[KnowledgeBaseSummary]:
    is_admin = await is_tenant_admin_user_principal(current_user, detail=_AGENT_KB_ADMIN_DETAIL)
    kbs = await list_knowledge_bases(
        db=await get_database(),
        agent_id=agent.id,
        user_id=current_user.user_id,
        include_private=is_admin,
        enforce_read_policy=True,
        include_unavailable=include_unavailable,
        session=session,
    )
    with knowledge_base_api_errors():
        scope_context = await resolve_knowledge_base_scope_context(request, current_user)
    visible_ids = [
        kb.id
        for kb in kbs
        if runtime_resource_is_enabled(
            current_user, resource_type="knowledge_base", resource_name=kb.name, resource_id=kb.id
        )
        and await scope_context_allows_knowledge_base(scope_context, kb, manage=False)
    ]
    if not visible_ids:
        return []
    return await _summaries(
        visible_ids, request=request, current_user=current_user, is_tenant_admin=is_admin, session=session
    )


async def _assign_knowledge_base(
    agent: AgentRef, knowledge_base_id: UUID, current_user: AuthenticatedPrincipal, *, request: Request
) -> KnowledgeBaseSummary:
    kb_id = str(knowledge_base_id)
    with knowledge_base_api_errors(kb_id):
        kb = await get_authorized_kb_from_database(kb_id, current_user, request=request, write=True)
        authorize_kb_assignment = await knowledge_base_assignment_authorizer(request, current_user)
    if not kb.available:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "knowledge_base_unavailable",
            f"Knowledge base '{kb.name}' is unavailable and cannot be assigned to an agent.",
        )
    try:
        await attach_agent_resource_with_required_tools(
            await get_database(),
            agent.id,
            resource_type="knowledge_base",
            resource_id=kb_id,
            authorize_kb_assignment=authorize_kb_assignment,
        )
    except ValueError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, "knowledge_base_assignment_conflict", str(exc)) from exc
    await invalidate_agent_resource_runtime_cache(agent.id, tools=True, operation="knowledge base attachment")
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    is_admin = await is_tenant_admin_user_principal(current_user, detail=_AGENT_KB_ADMIN_DETAIL)
    (summary,) = await _summaries([kb_id], request=request, current_user=current_user, is_tenant_admin=is_admin)
    return summary


async def _unassign_knowledge_base(
    agent: AgentRef, knowledge_base_id: UUID, current_user: AuthenticatedPrincipal, *, request: Request
) -> None:
    kb_id = str(knowledge_base_id)
    with knowledge_base_api_errors(kb_id):
        await get_authorized_kb_from_database(kb_id, current_user, request=request, write=True)
    try:
        removed = await (await get_database()).unassign_knowledge_base(agent.id, kb_id)
    except RequiredResourceError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, "knowledge_base_assignment_conflict", str(exc)) from exc
    if removed:
        await invalidate_agent_resource_runtime_cache(agent.id, tools=False, operation="knowledge base detachment")
        invalidate_tenant_prompt_block_cache(current_user.tenant_name)


router = APIRouter(tags=["knowledge-bases"])
router.include_router(
    agent_assignment_router(
        AgentAssignmentSpec(
            segment="knowledge-bases",
            id_param="knowledge_base_id",
            id_type=UUID,
            response_model=KnowledgeBaseSummary,
            authorize_read=_authorize_assignment_read,
            authorize_write=_authorize_assignment_write,
            list_assigned=_list_agent_knowledge_bases,
            assign=_assign_knowledge_base,
            unassign=_unassign_knowledge_base,
            request_scoped=True,
        )
    )
)
