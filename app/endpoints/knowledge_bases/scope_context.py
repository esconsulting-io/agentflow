"""Request-scoped knowledge-base ownership authority."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from typing import Any

from fastapi import HTTPException, Request

from app.endpoints.admin_scopes import require_resolved_scope_leaf
from app.endpoints.principal_guards import is_tenant_admin_principal, require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, selected_scope_from_headers
from framework.execution.scoped_runtime import (
    has_runtime_scope_context,
    runtime_effective_resources,
    runtime_resource_type_is_governed,
)
from framework.knowledge.scope_policy import (
    KNOWLEDGE_BASE_SCOPE_ENFORCEMENT_ENV,
    KnowledgeBaseScopeAuthority,
    KnowledgeBaseScopeEnforcementError,
    KnowledgeBaseScopeProjection,
    scope_refs_from_runtime_path,
    strict_knowledge_base_creation_enabled,
    strict_knowledge_base_reads_enabled,
)
from framework.plugins.contracts import ScopeRef
from framework.services.scoped_config_effective_service import compute_effective_resource_bindings
from framework.services.scoped_resource_binding_service import ScopedResourceBindingService

_REQUEST_STATE_KEY = "_knowledge_base_scope_context"
_REQUEST_STATE_LOCK_KEY = "_knowledge_base_scope_context_lock"
_SCOPE_PATH_HEADER = "x-agentflow-scope-path"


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


def _selected_scope_path_from_headers(
    request: Request,
    *,
    selected: ScopeRef,
) -> tuple[ScopeRef, ...] | None:
    """Parse an asserted admin path without treating it as authority."""
    raw = request.headers.get(_SCOPE_PATH_HEADER)
    if not raw or not raw.strip():
        return None
    try:
        decoded = json.loads(raw)
        if not isinstance(decoded, list) or not decoded:
            raise ValueError("scope path must be a non-empty array")
        path: list[ScopeRef] = []
        for segment in decoded:
            if not isinstance(segment, dict):
                raise ValueError("scope path segments must be objects")
            provider = segment.get("provider")
            scope_type = segment.get("scopeType")
            scope_id = segment.get("scopeId")
            if not all(isinstance(value, str) and value.strip() for value in (provider, scope_type, scope_id)):
                raise ValueError("scope path fields must be non-empty strings")
            path.append(
                ScopeRef(
                    provider=provider.strip(),
                    scope_type=scope_type.strip(),
                    scope_id=scope_id.strip(),
                )
            )
    except (RecursionError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=403, detail="Selected scope path header is invalid.") from exc
    if any(ref.provider != selected.provider for ref in path) or path[-1] != selected:
        raise HTTPException(status_code=403, detail="Selected scope path header is invalid.")
    return tuple(path)


async def selected_knowledge_base_scope_path(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> tuple[ScopeRef, ...] | None:
    """Resolve durable creation ownership from runtime authority or admin selection."""
    if has_runtime_scope_context(current_user):
        path = scope_refs_from_runtime_path(current_user.runtime_scope_path)
        if not path:
            raise HTTPException(status_code=403, detail="Runtime knowledge-base scope is unavailable.")
        return path
    selected = selected_scope_from_headers(request)
    if selected is None:
        return None
    asserted_path = None
    if await is_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for asserted scope paths."
    ):
        asserted_path = _selected_scope_path_from_headers(request, selected=selected)
    return await require_resolved_scope_leaf(
        provider_id=selected.provider,
        scope_type=selected.scope_type,
        scope_id=selected.scope_id,
        current_principal=current_user,
        asserted_path=list(asserted_path) if asserted_path is not None else None,
    )


async def knowledge_base_creation_scope_path(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> tuple[ScopeRef, ...] | None:
    """Resolve owner intent without treating read selection as write authority."""
    if has_runtime_scope_context(current_user):
        return await selected_knowledge_base_scope_path(request, current_user)
    selected = selected_scope_from_headers(request)
    if selected is None:
        _require_selected_scope(creation=True)
        return None
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required to create a scoped knowledge base.",
    )
    asserted_path = _selected_scope_path_from_headers(request, selected=selected)
    return await require_resolved_scope_leaf(
        provider_id=selected.provider,
        scope_type=selected.scope_type,
        scope_id=selected.scope_id,
        current_principal=current_user,
        asserted_path=list(asserted_path) if asserted_path is not None else None,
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
                _require_selected_scope(creation=False)
                # Explicit compatibility phase for clients released before
                # scope selection became mandatory.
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
    "knowledge_base_creation_scope_path",
    "resolve_knowledge_base_scope_context",
    "scope_context_allows_knowledge_base",
    "selected_knowledge_base_scope_path",
]
