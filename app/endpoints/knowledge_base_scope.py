"""Agent-scoped knowledge-base request validation."""

import asyncio
from typing import Any

from fastapi import HTTPException, Request

from app.endpoints.knowledge_bases.helpers import (
    get_authorized_kb_from_database,
    visible_knowledge_base_ids,
)
from app.endpoints.knowledge_bases.scope_context import resolve_knowledge_base_scope_context
from app.endpoints.principal_guards import is_tenant_admin_user_principal
from app.endpoints.shared import logger
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.context.tool_context import set_knowledge_base_scope
from framework.database.connection import get_database
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.knowledge_bases import list_knowledge_bases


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
            include_private=await is_tenant_admin_user_principal(
                current_user,
                detail="Tenant admin permission required for private knowledge bases.",
            ),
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
    scope_context = await resolve_knowledge_base_scope_context(request, current_user)
    set_knowledge_base_scope(scope_context.execution_projection())


async def resolve_agent_knowledge_base_scope(
    *,
    db: Any,
    agent_db_id: str | None,
    agent_name: str,
    requested_kb_ids: list[str] | None,
    current_user: AuthenticatedPrincipal,
    http_request: Request | None = None,
    skip_not_found: bool = False,
) -> list[str] | None:
    """Return requested KB IDs after verifying assignment and caller read access."""
    requested = requested_kb_ids
    if requested is None:
        return None
    if not requested:
        return []
    if len(requested) != len(set(requested)):
        raise HTTPException(status_code=400, detail="knowledge_bases cannot contain duplicate values")

    if not agent_db_id:
        logger.warning(f"Run-scoped KB search denied because agent '{agent_name}' has no database id")
        raise HTTPException(
            status_code=403,
            detail="No requested knowledge bases are assigned to this agent.",
        )

    assigned_kb_ids = await db.get_knowledge_bases(agent_db_id)
    denied_kb_ids = [kb_id for kb_id in requested if kb_id not in assigned_kb_ids]
    if not denied_kb_ids:
        visible_assigned_kb_ids = set(await visible_knowledge_base_ids(http_request, current_user, assigned_kb_ids))
        denied_kb_ids = [kb_id for kb_id in requested if kb_id not in visible_assigned_kb_ids]
    if denied_kb_ids:
        logger.warning(f"Run-scoped KB search denied {len(denied_kb_ids)} KB(s) not assigned to agent '{agent_name}'")
        denied_ids = ", ".join(denied_kb_ids)
        if len(denied_kb_ids) == len(requested):
            detail = "No requested knowledge bases are assigned to this agent."
        else:
            detail = "One or more requested knowledge bases are not assigned to this agent."
        raise HTTPException(status_code=403, detail=f"{detail} Denied knowledge base IDs: {denied_ids}")

    semaphore = asyncio.Semaphore(10)

    async def authorize(kb_id: str):
        async with semaphore:
            await get_authorized_kb_from_database(
                kb_id,
                current_user,
                require_available=True,
                request=http_request,
                metadata_only=True,
            )

    results = await asyncio.gather(*(authorize(kb_id) for kb_id in requested), return_exceptions=skip_not_found)
    if skip_not_found:
        allowed = []
        for kb_id, result in zip(requested, results, strict=True):
            if isinstance(result, HTTPException) and result.status_code == 404:
                continue
            if isinstance(result, BaseException):
                raise result
            allowed.append(kb_id)
        return allowed
    return requested
