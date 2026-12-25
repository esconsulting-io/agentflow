"""Verify selected scope ancestry and bind it to authenticated principals."""

from __future__ import annotations

import json

from fastapi import Depends, Request

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.principal_guards import is_tenant_admin_principal, require_tenant_admin_principal
from agentflow_core.app.endpoints.scope_payload import scope_path_payload
from agentflow_core.app.endpoints.scope_tenant_authorization import require_scope_tenant_mapping
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.app.scope_headers import (
    AGENTFLOW_SCOPE_PATH_HEADER,
    IncompleteSelectedScopeHeaders,
    InvalidSelectedScopeHeaders,
    selected_scope_ref_from_headers,
)
from agentflow_core.budget.contributed_context import resolve_budget_context
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import (
    ConversationScopePolicy,
    PersonalScopePolicy,
    PluginProviderUnavailableError,
    ScopePath,
    ScopeRef,
    ValidatedScopePathResolver,
)
from agentflow_core.plugins.registry import PluginProviderNotFoundError, plugin_registry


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


def _authorize_legacy_personal_scope(scope: ScopeRef, current_user: AuthenticatedPrincipal, is_admin: bool) -> None:
    if not is_admin and current_user.account_id is None:
        raise ApiError(403, ErrorCode.SCOPE_ACCOUNT_REQUIRED, "Selected scope requires a signed account claim.")
    if scope.scope_type != "account" and not (is_admin and scope.scope_type == "hq"):
        raise ApiError(
            403, ErrorCode.PERSONAL_SCOPE_REQUIRED, "Selected scope type is not supported for personal resources."
        )
    if not is_admin and scope.scope_id != current_user.account_id:
        raise ApiError(
            403, ErrorCode.SCOPE_ACCOUNT_MISMATCH, "Selected scope does not match the authenticated account."
        )


async def resolve_verified_scope_selection(
    request: Request,
    current_user: AuthenticatedPrincipal,
    *,
    scope_label: str,
    personal_scope_admin: bool | None = None,
    strict_path: bool = False,
) -> tuple[str, ScopePath] | None:
    """Verify selected ancestry and tenant mapping after any personal scope policy check."""

    try:
        scope = selected_scope_ref_from_headers(request)
    except IncompleteSelectedScopeHeaders as exc:
        raise ApiError(
            403,
            ErrorCode.SCOPE_HEADERS_INCOMPLETE,
            f"{scope_label} scope headers must identify one complete selected scope.",
        ) from exc
    except InvalidSelectedScopeHeaders as exc:
        raise ApiError(403, ErrorCode.SCOPE_HEADERS_INVALID, f"{scope_label} scope headers are invalid.") from exc
    if scope is None:
        return None
    provider_id = scope.provider
    configured_provider = config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER.strip()
    if provider_id != configured_provider:
        raise ApiError(
            403, ErrorCode.SCOPE_PROVIDER_NOT_FOUND, f"{scope_label} scope provider is not configured for this tenant."
        )

    plugin_principal = to_plugin_auth_principal(current_user)
    try:
        resolver = plugin_registry.get_scope_resolver(provider_id)
        if personal_scope_admin is not None:
            if isinstance(resolver, PersonalScopePolicy):
                try:
                    answer = resolver.authorize_personal_scope(
                        principal=plugin_principal, scope=scope, is_tenant_admin=personal_scope_admin
                    )
                    if answer is not None:
                        raise ValueError("Unexpected personal scope answer")
                except (PermissionError, ValueError) as exc:
                    raise ApiError(403, ErrorCode.PERSONAL_SCOPE_REQUIRED, "Personal scope denied.") from exc
                except Exception as exc:
                    raise ApiError(
                        503, ErrorCode.SCOPE_RESOLVER_UNAVAILABLE, "Personal scope policy unavailable."
                    ) from exc
            else:
                _authorize_legacy_personal_scope(scope, current_user, personal_scope_admin)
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
        policy = ConversationScopePolicy if personal_scope_admin is None else PersonalScopePolicy
        if (strict_path or isinstance(resolver, policy)) and not isinstance(scope_path, ScopePath):
            raise ValueError("Invalid selected path")
        if scope_path.leaf != scope:
            raise ValueError("selected scope did not resolve to the requested leaf")
        if strict_path or isinstance(resolver, policy):
            refs = tuple(segment.ref for segment in scope_path.segments)
            if asserted_path and tuple(asserted_path) != refs:
                raise ValueError("Selected ancestry changed")
            for index, segment in enumerate(scope_path.segments):
                if segment.parent_ref != (refs[index - 1] if index else None) or segment.disabled:
                    raise ValueError("Invalid selected ancestry")
        await require_scope_tenant_mapping(
            principal=plugin_principal,
            path=tuple(segment.ref for segment in scope_path.segments),
        )
    except (PluginProviderNotFoundError, PluginProviderUnavailableError) as exc:
        raise ApiError(
            503, ErrorCode.SCOPE_RESOLVER_UNAVAILABLE, f"{scope_label} scope resolution is temporarily unavailable."
        ) from exc
    except (TypeError, ValueError) as exc:
        raise ApiError(
            403, ErrorCode.SELECTED_SCOPE_DENIED, f"{scope_label} scope is invalid or no longer authorized."
        ) from exc

    return provider_id, scope_path


async def resolve_admin_scope_selection(
    request: Request,
    current_user: AuthenticatedPrincipal,
    *,
    scope_label: str = "Budget",
    strict_path: bool = False,
    admin_detail: str = "Tenant admin permission required for budget settings.",
) -> tuple[str, ScopePath] | None:
    await require_tenant_admin_principal(current_user, detail=admin_detail)
    return await resolve_verified_scope_selection(
        request,
        current_user,
        scope_label=scope_label,
        strict_path=strict_path,
    )


async def resolve_scoped_personal_principal(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> AuthenticatedPrincipal:
    """Bind personal resources to a scope authorized by the configured provider."""

    is_admin = await is_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for selected scope.",
    )
    selection = await resolve_verified_scope_selection(
        request,
        current_user,
        scope_label="Selected",
        personal_scope_admin=is_admin,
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
        raise ApiError(
            503, ErrorCode.BUDGET_SCOPE_UNAVAILABLE, "Budget scope resolution is temporarily unavailable."
        ) from exc
    except (TypeError, ValueError) as exc:
        raise ApiError(403, ErrorCode.BUDGET_SCOPE_DENIED, "Budget scope is invalid or no longer authorized.") from exc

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
