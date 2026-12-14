"""Agent-scoped knowledge-base request validation."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import Request

from app.api_errors import ApiError
from app.endpoints.knowledge_bases.api_errors import KnowledgeBaseAccessDenied, KnowledgeBaseNotFound
from app.endpoints.knowledge_bases.authorization import resolve_knowledge_base_scope, visible_knowledge_base_ids
from app.endpoints.principal_guards import is_tenant_admin_user_principal
from app.endpoints.shared import logger
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.context.tool_context import set_knowledge_base_scope
from framework.database.agent_assignment_store import AgentAssignmentStore
from framework.database.connection import get_database
from framework.error_codes import ErrorCode
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.knowledge.access_policy import can_read_knowledge_base
from framework.knowledge.catalog import list_knowledge_bases
from framework.knowledge.kb_catalog_reads import active_kb_scope_rows
from framework.knowledge.knowledge_base_scope_service import knowledge_base_scope_allows
from framework.plugins.knowledge_scope import owner_scope_from_columns
from framework.utils.db_session import session_scope

if TYPE_CHECKING:
    from framework.database.session import DbSession

_PRIVATE_KB_ADMIN_DETAIL = "Tenant admin permission required for private knowledge bases."


async def resolve_requested_agent_knowledge_base_scope(
    *,
    db: Any | None = None,
    agent_db_id: str | None,
    agent_name: str,
    requested_kb_ids: list[str] | None,
    current_user: AuthenticatedPrincipal,
    http_request: Request | None = None,
    resolve_default_catalog: bool = False,
) -> list[str] | None:
    """Resolve a request KB scope while preserving allowlist semantics.

    ``None`` means "use each executing agent's assigned KBs". Selected/runtime
    owner authority is carried separately so delegated agents project their own
    assignments instead of inheriting the root agent's list. ``[]`` disables
    KBs for the run. ``resolve_default_catalog`` turns an omitted selection into
    the agent's assigned readable catalog for automatic recall enrichment only.
    """
    requested = requested_kb_ids
    if http_request is not None:
        await bind_knowledge_base_scope_authority(http_request, current_user)
    if requested is None:
        if not resolve_default_catalog:
            return None
        if not agent_db_id:
            return []
        scoped_db = db or await get_database()
        assigned_kbs = await list_knowledge_bases(
            db=scoped_db,
            agent_id=agent_db_id,
            user_id=current_user.user_id,
            include_private=await is_tenant_admin_user_principal(current_user, detail=_PRIVATE_KB_ADMIN_DETAIL),
            enforce_read_policy=True,
        )
        enabled_kb_ids = [
            kb.id
            for kb in assigned_kbs
            if runtime_resource_is_enabled(
                current_user,
                resource_type="knowledge_base",
                resource_name=kb.name,
                resource_id=kb.id,
            )
        ]
        return await visible_knowledge_base_ids(http_request, current_user, enabled_kb_ids)
    if not requested:
        return []
    return await resolve_agent_knowledge_base_scope(
        db=db or await get_database(),
        agent_db_id=agent_db_id,
        agent_name=agent_name,
        requested_kb_ids=requested,
        current_user=current_user,
        http_request=http_request,
    )


async def bind_knowledge_base_scope_authority(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> None:
    """Carry HTTP or verified worker-principal authority into this task and its children."""
    set_knowledge_base_scope(await resolve_knowledge_base_scope(request, current_user))


async def resolve_agent_knowledge_base_scope(
    *,
    db: Any,
    agent_db_id: str | None,
    agent_name: str,
    requested_kb_ids: list[str] | None,
    current_user: AuthenticatedPrincipal,
    http_request: Request | None = None,
    session: DbSession | None = None,
) -> list[str] | None:
    """Return requested KB IDs after verifying assignment and caller read access in two queries.

    A KB the agent is not assigned, or that the caller's scope does not reach, is a 403 naming the denied IDs. An
    assigned KB in scope that is unavailable, private to another user, or disabled for this run is a 404.
    """
    requested = requested_kb_ids
    if requested is None:
        return None
    if not requested:
        return []
    if len(requested) != len(set(requested)):
        raise ApiError(400, ErrorCode.DUPLICATE_KNOWLEDGE_BASE, "knowledge_bases cannot contain duplicate values")

    if not agent_db_id:
        logger.warning(
            f"Run-scoped KB search denied because agent '{agent_name}' has no database id",
            event="kb_scope.run_search.agent_id_missing",
        )
        raise KnowledgeBaseAccessDenied("No requested knowledge bases are assigned to this agent.")

    assigned_kb_ids = set(await AgentAssignmentStore(db).get_knowledge_bases(agent_db_id))
    denied_kb_ids = [kb_id for kb_id in requested if kb_id not in assigned_kb_ids]
    reachable: dict[str, Any] = {}
    if not denied_kb_ids:
        scope = await resolve_knowledge_base_scope(http_request, current_user)
        async with session_scope(db, session) as scoped:
            rows = await active_kb_scope_rows(scoped, requested)
        reachable = {
            str(row.id): row
            for row in rows
            if knowledge_base_scope_allows(
                scope,
                kb_id=str(row.id),
                owner_scope=owner_scope_from_columns(row.owner_provider, row.owner_scope_type, row.owner_scope_id),
                manage=False,
            )
        }
        denied_kb_ids = [kb_id for kb_id in requested if kb_id not in reachable]
    if denied_kb_ids:
        logger.warning(
            f"Run-scoped KB search denied {len(denied_kb_ids)} KB(s) not assigned to agent '{agent_name}'",
            event="kb_scope.run_search.denied",
        )
        denied_ids = ", ".join(denied_kb_ids)
        if len(denied_kb_ids) == len(requested):
            detail = "No requested knowledge bases are assigned to this agent."
        else:
            detail = "One or more requested knowledge bases are not assigned to this agent."
        raise KnowledgeBaseAccessDenied(f"{detail} Denied knowledge base IDs: {denied_ids}")

    is_admin = await is_tenant_admin_user_principal(current_user, detail=_PRIVATE_KB_ADMIN_DETAIL)
    for kb_id in requested:
        row = reachable[kb_id]
        if not (
            row.available
            and runtime_resource_is_enabled(
                current_user, resource_type="knowledge_base", resource_name=row.name, resource_id=kb_id
            )
            and can_read_knowledge_base(row, user_id=current_user.user_id, is_tenant_admin=is_admin)
        ):
            raise KnowledgeBaseNotFound(kb_id)
    return requested
