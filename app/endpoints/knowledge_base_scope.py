"""Agent-scoped knowledge-base request validation."""

from typing import Any
import uuid

from fastapi import HTTPException, Request
import sqlalchemy as sa

from app.endpoints.knowledge_bases.api_errors import KnowledgeBaseAccessDenied, KnowledgeBaseNotFound
from app.endpoints.knowledge_bases.authorization import resolve_knowledge_base_scope, visible_knowledge_base_ids
from app.endpoints.principal_guards import is_tenant_admin_user_principal
from app.endpoints.shared import logger
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.context.tool_context import set_knowledge_base_scope
from framework.database.connection import get_database
from framework.database.migration_models import KnowledgeBaseModel
from framework.evals.knowledge import knowledge_base_is_selected
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.knowledge.access_policy import can_read_knowledge_base
from framework.knowledge.scope_policy import owner_scope_from_columns
from framework.knowledge_bases import list_knowledge_bases
from framework.services.knowledge_base_scope_service import knowledge_base_scope_allows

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
    """Bind cached request authority in the current asyncio task context."""
    if request is None:
        set_knowledge_base_scope(None)
        return
    set_knowledge_base_scope(await resolve_knowledge_base_scope(request, current_user))


async def resolve_agent_knowledge_base_scope(
    *,
    db: Any,
    agent_db_id: str | None,
    agent_name: str,
    requested_kb_ids: list[str] | None,
    current_user: AuthenticatedPrincipal,
    http_request: Request | None = None,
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
        raise HTTPException(status_code=400, detail="knowledge_bases cannot contain duplicate values")

    if not agent_db_id:
        logger.warning(f"Run-scoped KB search denied because agent '{agent_name}' has no database id")
        raise KnowledgeBaseAccessDenied("No requested knowledge bases are assigned to this agent.")

    assigned_kb_ids = set(await db.get_knowledge_bases(agent_db_id))
    denied_kb_ids = [kb_id for kb_id in requested if kb_id not in assigned_kb_ids]
    reachable: dict[str, Any] = {}
    if not denied_kb_ids:
        scope = await resolve_knowledge_base_scope(http_request, current_user)
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.select(
                    KnowledgeBaseModel.id,
                    KnowledgeBaseModel.name,
                    KnowledgeBaseModel.available,
                    KnowledgeBaseModel.is_public,
                    KnowledgeBaseModel.created_by_user_id,
                    KnowledgeBaseModel.owner_provider,
                    KnowledgeBaseModel.owner_scope_type,
                    KnowledgeBaseModel.owner_scope_id,
                ).where(
                    KnowledgeBaseModel.id.in_([uuid.UUID(kb_id) for kb_id in requested]),
                    KnowledgeBaseModel.is_active.is_(True),
                )
            )
            rows = result.all()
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
        logger.warning(f"Run-scoped KB search denied {len(denied_kb_ids)} KB(s) not assigned to agent '{agent_name}'")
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
            and knowledge_base_is_selected(kb_id)
            and runtime_resource_is_enabled(
                current_user, resource_type="knowledge_base", resource_name=row.name, resource_id=kb_id
            )
            and can_read_knowledge_base(row, user_id=current_user.user_id, is_tenant_admin=is_admin)
        ):
            raise KnowledgeBaseNotFound(kb_id)
    return requested
