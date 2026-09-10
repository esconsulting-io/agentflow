"""Request-scoped knowledge-base ownership authority."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request

from app.endpoints.admin_scopes import require_resolved_scope_leaf
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, selected_scope_from_headers
from framework.execution.scoped_runtime import (
    has_runtime_scope_context,
    runtime_effective_resources,
    runtime_resource_type_is_governed,
)
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority, scope_refs_from_runtime_path
from framework.plugins.contracts import ScopeRef
from framework.services.scoped_config_effective_service import compute_effective_resource_bindings
from framework.services.scoped_resource_binding_service import ScopedResourceBindingService

_REQUEST_STATE_KEY = "_knowledge_base_scope_context"
_REQUEST_STATE_LOCK_KEY = "_knowledge_base_scope_context_lock"


@dataclass(frozen=True, slots=True)
class KnowledgeBaseScopeContext:
    """Canonical owner authority plus the request's effective KB projection."""

    authority: KnowledgeBaseScopeAuthority | None
    effective_kb_ids: frozenset[str] | None = None
    bound_kb_ids: frozenset[str] | None = None
    exact_projection: bool = False
    runtime: bool = False


async def selected_knowledge_base_scope_path(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> tuple[ScopeRef, ...] | None:
    """Resolve an optional admin-selected scope; headers only select authority."""
    if has_runtime_scope_context(current_user):
        return None
    selected = selected_scope_from_headers(request)
    if selected is None:
        return None
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for scoped knowledge bases.",
    )
    return await require_resolved_scope_leaf(
        provider_id=selected.provider,
        scope_type=selected.scope_type,
        scope_id=selected.scope_id,
        current_principal=current_user,
    )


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

        if has_runtime_scope_context(current_user):
            path = scope_refs_from_runtime_path(current_user.runtime_scope_path)
            governed = runtime_resource_type_is_governed(current_user, resource_type="knowledge_base")
            context = KnowledgeBaseScopeContext(
                authority=KnowledgeBaseScopeAuthority(
                    selected_path=path,
                    deny_all=governed and not path,
                ),
                effective_kb_ids=frozenset(runtime_effective_resources(current_user).knowledge_bases or ()),
                exact_projection=governed,
                runtime=True,
            )
        else:
            path = await selected_knowledge_base_scope_path(request, current_user)
            if path is None:
                # Compatibility mode for unscoped callers. Strict rollout later
                # requires an explicit product selection as well.
                context = KnowledgeBaseScopeContext(authority=None)
            else:
                path_bindings = await ScopedResourceBindingService().list_bindings_for_path(
                    provider=path[0].provider,
                    path=path,
                    resource_type="knowledge_base",
                )
                effective_bindings = compute_effective_resource_bindings(
                    path_bindings,
                    leaf_scope=path[-1],
                )
                context = KnowledgeBaseScopeContext(
                    authority=KnowledgeBaseScopeAuthority(selected_path=path),
                    effective_kb_ids=frozenset(
                        binding.resource_id
                        for binding in effective_bindings
                        if binding.resource_type == "knowledge_base"
                    ),
                    bound_kb_ids=frozenset(binding.resource_id for binding in path_bindings),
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
    if context.authority is None:
        return True
    owner_scope = getattr(kb, "owner_scope", None)
    if owner_scope is None:
        return False
    owner_allowed = (
        context.authority.can_manage_owner(owner_scope) if manage else context.authority.can_read_owner(owner_scope)
    )
    if not owner_allowed:
        return False
    if manage:
        # Distribution bindings can hide a KB from reads, but its immutable
        # owner must retain management authority to repair or remove them.
        return True

    kb_id = str(getattr(kb, "id", ""))
    effective_ids = context.effective_kb_ids or frozenset()
    if context.runtime:
        return not context.exact_projection or kb_id in effective_ids

    # A binding is an explicit narrowing/distribution decision inside the
    # immutable owner boundary. Unbound, explicitly owned KBs inherit directly
    # from their owner; ownerless rows were already denied above.
    if context.bound_kb_ids is not None:
        return kb_id not in context.bound_kb_ids or kb_id in effective_ids
    return True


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
