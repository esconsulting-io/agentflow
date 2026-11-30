"""Verify selected scope ancestry and bind it to authenticated principals."""

from __future__ import annotations

import json

from fastapi import Depends, HTTPException, Request, status

from app.endpoints.principal_guards import is_tenant_admin_principal, require_tenant_admin_principal
from app.endpoints.scope_payload import scope_path_payload
from app.endpoints.scope_tenant_authorization import require_scope_tenant_mapping
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from app.scope_headers import (
    AGENTFLOW_SCOPE_PATH_HEADER,
    IncompleteSelectedScopeHeaders,
    InvalidSelectedScopeHeaders,
    selected_scope_ref_from_headers,
)
from config import settings as config_settings
from framework.budget.contributed_context import resolve_budget_context
from framework.plugins.contracts import (
    PluginProviderUnavailableError,
    ScopePath,
    ScopeRef,
    ValidatedScopePathResolver,
)
from framework.plugins.principal_adapter import to_plugin_auth_principal
from framework.plugins.registry import PluginProviderNotFoundError, plugin_registry

_PERSONAL_ADMIN_SCOPE_TYPES = frozenset({"account", "hq"})
_PERSONAL_MEMBER_SCOPE_TYPES = frozenset({"account"})


def _asserted_scope_path(request: Request, *, provider_id: str) -> list[ScopeRef]:
    """Parse advisory ancestry for provider-side validation."""

    raw = request.headers.get(AGENTFLOW_SCOPE_PATH_HEADER)
    if raw is None:
        return []
    if not raw or raw != raw.strip():
        raise ValueError("scope path header must be exact non-empty JSON")
    try:
        decoded = json.loads(raw)
    except ValueError as exc:
        raise ValueError("scope path header is not valid JSON") from exc
    if not isinstance(decoded, list) or not decoded:
        raise ValueError("scope path header must be a non-empty array")
    refs: list[ScopeRef] = []
    for entry in decoded:
        if not isinstance(entry, dict) or set(entry) != {"provider", "scopeType", "scopeId"}:
            raise ValueError("scope path segments must contain only provider, scopeType, and scopeId")
        scope_type = entry["scopeType"]
        scope_id = entry["scopeId"]
        segment_provider = entry["provider"]
        if any(
            not isinstance(value, str) or not value or value != value.strip()
            for value in (segment_provider, scope_type, scope_id)
        ):
            raise ValueError("scope path segments require exact non-empty strings")
        if segment_provider != provider_id:
            raise ValueError("scope path segments must use the selected provider")
        refs.append(ScopeRef(provider=provider_id, scope_type=scope_type, scope_id=scope_id))
    return refs


def principal_with_verified_scope(
    current_user: AuthenticatedPrincipal,
    *,
    provider_id: str,
    scope_path: ScopePath,
) -> AuthenticatedPrincipal:
    return current_user.model_copy(
        update={
            "runtime_provider": provider_id,
            "runtime_scope_path": tuple(scope_path_payload(scope_path)),
        }
    )


async def resolve_verified_scope_selection(
    request: Request,
    current_user: AuthenticatedPrincipal,
    *,
    scope_label: str,
    expected_scope_id: str | None = None,
    allowed_scope_types: frozenset[str] | None = None,
) -> tuple[str, ScopePath] | None:
    """Verify selected ancestry, optional signed leaf, and tenant mapping."""

    try:
        scope = selected_scope_ref_from_headers(request)
    except IncompleteSelectedScopeHeaders as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{scope_label} scope headers must identify one complete selected scope.",
        ) from exc
    except InvalidSelectedScopeHeaders as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{scope_label} scope headers are invalid.",
        ) from exc
    if scope is None:
        return None
    provider_id = scope.provider
    scope_type = scope.scope_type
    scope_id = scope.scope_id
    if allowed_scope_types is not None and scope_type not in allowed_scope_types:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{scope_label} scope type is not supported for personal resources.",
        )
    if expected_scope_id is not None and scope_id != expected_scope_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Selected scope does not match the authenticated account.",
        )
    configured_provider = config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER.strip()
    if provider_id != configured_provider:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{scope_label} scope provider is not configured for this tenant.",
        )

    plugin_principal = to_plugin_auth_principal(current_user)
    try:
        resolver = plugin_registry.get_scope_resolver(provider_id)
        asserted_path = _asserted_scope_path(request, provider_id=provider_id)
        if asserted_path and isinstance(resolver, ValidatedScopePathResolver):
            if asserted_path[-1] != scope:
                raise ValueError("asserted scope path does not end at the requested leaf")
            scope_path = await resolver.resolve_validated_scope_path(
                principal=plugin_principal,
                path=tuple(asserted_path),
            )
        else:
            scope_path = await resolver.resolve_scope_path(principal=plugin_principal, scope=scope)
            if scope_path is None:
                raise ValueError("selected scope did not resolve")
            if isinstance(resolver, ValidatedScopePathResolver):
                scope_path = await resolver.resolve_validated_scope_path(
                    principal=plugin_principal,
                    path=tuple(segment.ref for segment in scope_path.segments),
                )
        if scope_path.leaf != scope:
            raise ValueError("selected scope did not resolve to the requested leaf")
        await require_scope_tenant_mapping(
            principal=plugin_principal,
            path=tuple(segment.ref for segment in scope_path.segments),
        )
    except (PluginProviderNotFoundError, PluginProviderUnavailableError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"{scope_label} scope resolution is temporarily unavailable.",
        ) from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{scope_label} scope is invalid or no longer authorized.",
        ) from exc

    return provider_id, scope_path


async def resolve_admin_scope_selection(
    request: Request,
    current_user: AuthenticatedPrincipal,
    *,
    scope_label: str = "Budget",
    admin_detail: str = "Tenant admin permission required for budget settings.",
) -> tuple[str, ScopePath] | None:
    await require_tenant_admin_principal(current_user, detail=admin_detail)
    return await resolve_verified_scope_selection(
        request,
        current_user,
        scope_label=scope_label,
    )


async def resolve_scoped_personal_principal(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> AuthenticatedPrincipal:
    """Bind personal resources to an admin selection or the caller's signed account."""

    is_admin = await is_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for selected scope.",
    )
    expected_scope_id: str | None = None
    allowed_scope_types = _PERSONAL_ADMIN_SCOPE_TYPES
    if not is_admin:
        allowed_scope_types = _PERSONAL_MEMBER_SCOPE_TYPES
        expected_scope_id = current_user.account_id
        if expected_scope_id is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Selected scope requires a signed account claim.",
            )
    selection = await resolve_verified_scope_selection(
        request,
        current_user,
        scope_label="Selected",
        expected_scope_id=expected_scope_id,
        allowed_scope_types=allowed_scope_types,
    )
    if selection is None:
        return current_user
    provider_id, scope_path = selection
    return principal_with_verified_scope(
        current_user,
        provider_id=provider_id,
        scope_path=scope_path,
    )


async def resolve_scoped_budget_principal(
    request: Request,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> AuthenticatedPrincipal:
    """Bind admin budget reads and writes to the selected canonical scope."""

    selection = await resolve_admin_scope_selection(request, current_user)
    if selection is None:
        return current_user
    provider_id, scope_path = selection
    plugin_principal = to_plugin_auth_principal(current_user)
    try:
        budget_context = await resolve_budget_context(
            principal=plugin_principal,
            tenant_name=current_user.tenant_name,
            scope_path=scope_path,
        )
    except (PluginProviderNotFoundError, PluginProviderUnavailableError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Budget scope resolution is temporarily unavailable.",
        ) from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Budget scope is invalid or no longer authorized.",
        ) from exc

    return principal_with_verified_scope(
        current_user,
        provider_id=provider_id,
        scope_path=scope_path,
    ).model_copy(update={"runtime_budget_context": budget_context})


__all__ = [
    "resolve_scoped_budget_principal",
    "principal_with_verified_scope",
    "resolve_admin_scope_selection",
    "resolve_scoped_personal_principal",
    "resolve_verified_scope_selection",
]
