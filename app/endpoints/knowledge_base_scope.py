"""Agent-scoped knowledge-base request validation."""

import asyncio
from typing import Any

from fastapi import HTTPException, Request

from app.endpoints.knowledge_bases.helpers import (
    get_authorized_kb_from_database,
    knowledge_base_owner_scope_path,
    prepare_knowledge_base_scope_access,
    selected_scope_allows_knowledge_base,
)
from app.endpoints.principal_guards import is_tenant_admin_user_principal
from app.endpoints.shared import logger
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE, AuthenticatedPrincipal
from framework.database.connection import get_database
from framework.execution.scoped_runtime import has_runtime_scope_context, runtime_resource_is_enabled
from framework.knowledge_bases import list_knowledge_bases

_KB_SCOPE_AUTHORIZATION_CONCURRENCY = 10


async def resolve_requested_agent_knowledge_base_scope(
    *,
    db: Any | None = None,
    agent_db_id: str | None,
    agent_name: str,
    requested_kb_ids: list[str] | None,
    current_user: AuthenticatedPrincipal,
    resolve_default_catalog: bool = False,
) -> list[str] | None:
    """Resolve a request KB scope while preserving allowlist semantics.

    None means "use all assigned KBs"; [] means "disable KBs for this run".
    """
    requested = requested_kb_ids
    if requested is None:
        if not has_runtime_scope_context(current_user) and not resolve_default_catalog:
            return None
        if not agent_db_id:
            return []
        scoped_db = db or await get_database()
        scope_request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/internal/knowledge-base-scope",
                "headers": [],
            }
        )
        owner_scope_path = await knowledge_base_owner_scope_path(scope_request, current_user)
        if getattr(current_user, "token_use", None) != RUNTIME_SESSION_TOKEN_USE:
            await prepare_knowledge_base_scope_access(scope_request, current_user)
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
        allowed: list[str] = []
        for kb in assigned_kbs:
            if not runtime_resource_is_enabled(
                current_user,
                resource_type="knowledge_base",
                resource_name=kb.name,
                resource_id=kb.id,
            ):
                continue
            if await selected_scope_allows_knowledge_base(
                scope_request,
                current_user,
                kb.id,
                owner_scope=kb.owner_scope,
                selected_scope_path=owner_scope_path,
            ):
                allowed.append(kb.id)
        return allowed
    if not requested:
        return []
    return await resolve_agent_knowledge_base_scope(
        db=db or await get_database(),
        agent_db_id=agent_db_id,
        agent_name=agent_name,
        requested_kb_ids=requested,
        current_user=current_user,
    )


async def resolve_agent_knowledge_base_scope(
    *,
    db: Any,
    agent_db_id: str | None,
    agent_name: str,
    requested_kb_ids: list[str] | None,
    current_user: AuthenticatedPrincipal,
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

    assigned_kb_ids = set(await db.get_knowledge_bases(agent_db_id))
    denied_kb_ids = [kb_id for kb_id in requested if kb_id not in assigned_kb_ids]
    if denied_kb_ids:
        logger.warning(f"Run-scoped KB search denied {len(denied_kb_ids)} KB(s) not assigned to agent '{agent_name}'")
        denied_ids = ", ".join(denied_kb_ids)
        if len(denied_kb_ids) == len(requested):
            detail = "No requested knowledge bases are assigned to this agent."
        else:
            detail = "One or more requested knowledge bases are not assigned to this agent."
        raise HTTPException(status_code=403, detail=f"{detail} Denied knowledge base IDs: {denied_ids}")

    scope_request: Request | None = None
    if has_runtime_scope_context(current_user):
        scope_request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/internal/knowledge-base-scope",
                "headers": [],
            }
        )
        await prepare_knowledge_base_scope_access(scope_request, current_user)

    semaphore = asyncio.Semaphore(_KB_SCOPE_AUTHORIZATION_CONCURRENCY)

    async def _authorize(kb_id: str) -> None:
        async with semaphore:
            await get_authorized_kb_from_database(
                kb_id,
                current_user,
                request=scope_request,
                require_available=True,
            )

    authorization_results = await asyncio.gather(
        *(_authorize(kb_id) for kb_id in requested),
        return_exceptions=skip_not_found,
    )

    if skip_not_found:
        allowed: list[str] = []
        for kb_id, result in zip(requested, authorization_results, strict=True):
            if result is None:
                allowed.append(kb_id)
                continue
            if isinstance(result, HTTPException) and result.status_code == 404:
                continue
            if isinstance(result, BaseException):
                raise result
        return allowed

    return requested
