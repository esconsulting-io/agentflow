"""Request-scoped knowledge-base ownership authority."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request

from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.execution.scoped_runtime import (
    runtime_effective_resources,
    runtime_resource_type_is_governed,
)
from framework.knowledge.scope_policy import (
    KNOWLEDGE_BASE_SCOPE_ENFORCEMENT_ENV,
    KnowledgeBaseScopeAuthority,
    KnowledgeBaseScopeEnforcementError,
    KnowledgeBaseScopeProjection,
    strict_knowledge_base_creation_enabled,
    strict_knowledge_base_reads_enabled,
)
from framework.plugins.contracts import ScopeRef

_REQUEST_STATE_KEY = "_knowledge_base_scope_context"
_REQUEST_STATE_LOCK_KEY = "_knowledge_base_scope_context_lock"


def _require_selected_scope(*, creation: bool) -> None:
    try:
        required = strict_knowledge_base_creation_enabled() if creation else strict_knowledge_base_reads_enabled()
    except KnowledgeBaseScopeEnforcementError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"{KNOWLEDGE_BASE_SCOPE_ENFORCEMENT_ENV} is invalid; knowledge-base access is unavailable.",
        ) from exc
    if required:
        raise HTTPException(status_code=403, detail="Knowledge-base scope selection is required.")


@dataclass(frozen=True, slots=True)
class KnowledgeBaseScopeContext:
    """Canonical owner authority plus the request's effective KB projection."""

    authority: KnowledgeBaseScopeAuthority | None
    effective_kb_ids: frozenset[str] | None = None
    bound_kb_ids: frozenset[str] | None = None
    exact_projection: bool = False
    runtime: bool = False

    def execution_projection(self) -> KnowledgeBaseScopeProjection | None:
        """Return the serializable authority carried by agent/tool execution."""
        if self.authority is None:
            return None
        return KnowledgeBaseScopeProjection(
            authority=self.authority,
            effective_kb_ids=self.effective_kb_ids,
            bound_kb_ids=self.bound_kb_ids,
            exact_projection=self.exact_projection,
            runtime=self.runtime,
        )


async def selected_knowledge_base_scope_path(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> tuple[ScopeRef, ...] | None:
    """Use the same verified owner path as current lifecycle and catalog routes."""
    from app.endpoints.knowledge_bases.helpers import knowledge_base_owner_scope_path

    return await knowledge_base_owner_scope_path(request, current_user)


async def resolve_knowledge_base_scope_context(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> KnowledgeBaseScopeContext:
    """Resolve the KB authority once for this request and cache only that decision."""
    cached = getattr(request.state, _REQUEST_STATE_KEY, None)
    if isinstance(cached, KnowledgeBaseScopeContext):
        return cached
    lock = getattr(request.state, _REQUEST_STATE_LOCK_KEY, None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        setattr(request.state, _REQUEST_STATE_LOCK_KEY, lock)

    # Multi-KB search authorizes several IDs concurrently. Single-flight the
    # provider and database work so every loader shares one verified decision.
    async with lock:
        cached = getattr(request.state, _REQUEST_STATE_KEY, None)
        if isinstance(cached, KnowledgeBaseScopeContext):
            return cached

        from app.endpoints.knowledge_bases.helpers import prepare_knowledge_base_scope_access
        from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE

        path = await selected_knowledge_base_scope_path(request, current_user)
        if getattr(current_user, "token_use", None) == RUNTIME_SESSION_TOKEN_USE:
            governed = runtime_resource_type_is_governed(current_user, resource_type="knowledge_base")
            context = KnowledgeBaseScopeContext(
                authority=KnowledgeBaseScopeAuthority(selected_path=path or (), deny_all=not path),
                effective_kb_ids=(
                    frozenset(runtime_effective_resources(current_user).knowledge_bases or ()) if governed else None
                ),
                exact_projection=governed,
                runtime=True,
            )
        elif path is None:
            _require_selected_scope(creation=False)
            context = KnowledgeBaseScopeContext(authority=None)
        else:
            await prepare_knowledge_base_scope_access(request, current_user)
            effective = request.state._agentflow_kb_effective_scope_config
            context = KnowledgeBaseScopeContext(
                authority=KnowledgeBaseScopeAuthority(selected_path=path),
                effective_kb_ids=frozenset(
                    binding.resource_id
                    for binding in effective.effective_resource_bindings
                    if binding.resource_type == "knowledge_base"
                ),
                exact_projection=True,
            )
        setattr(request.state, _REQUEST_STATE_KEY, context)
        return context


async def scope_context_allows_knowledge_base(
    context: KnowledgeBaseScopeContext,
    kb: Any,
    *,
    manage: bool,
) -> bool:
    """Apply owner boundary first, then binding/snapshot narrowing."""
    projection = context.execution_projection()
    owner_scope = getattr(kb, "owner_scope", None)
    if projection is None:
        # Compatibility preserves the ownerless namespace, never classified KBs.
        return owner_scope is None
    kb_id = str(getattr(kb, "id", ""))
    return projection.allows(kb_id=kb_id, owner_scope=owner_scope, manage=manage)


def foreign_knowledge_base(kb_id: str) -> HTTPException:
    """Return the shared non-disclosing foreign-object response."""
    return HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")


__all__ = [
    "KnowledgeBaseScopeContext",
    "foreign_knowledge_base",
    "resolve_knowledge_base_scope_context",
    "scope_context_allows_knowledge_base",
    "selected_knowledge_base_scope_path",
]
