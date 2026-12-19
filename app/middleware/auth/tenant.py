"""Tenant binding for authenticated requests: tenant context, service tier and provider-verified tenant mapping."""

from __future__ import annotations

import json

from fastapi import Request

from app.api_errors import ApiError
from app.auth_failures import auth_rejection
from app.middleware.auth.claims import _extract_token_scopes
from app.middleware.auth.headers import (
    TENANT_HEADER,
    _optional_header_value,
    _optional_identity_header_value,
    _selected_scope_from_headers,
)
from config.settings import settings
from framework.context.tool_context import set_tenant_context
from framework.database.connection import set_current_tenant, validate_tenant_name
from framework.error_codes import ErrorCode
from framework.llm.service_tier import set_tenant_service_tier
from framework.observability.enhanced_logger import get_logger
from framework.plugins.contracts import AuthPrincipal, ScopeRef, ValidatedScopePathResolver
from framework.plugins.registry import (
    DEFAULT_PROVIDER_ID,
    PluginProviderNotFoundError,
    is_builtin_provider,
    plugin_registry,
)
from framework.security.redaction import redact_text
from framework.settings.tenant_config_service import get_tenant_service_tier
from framework.utils.principal_ref import PrincipalRef

logger = get_logger()


def _apply_tenant_context(tenant_name: str, *, invalid_detail: str) -> str:
    """Bind both tenant ContextVars for the request from a resolved principal.

    The framework keeps two independent tenant ContextVars: the DB-routing one
    (``framework.database.CURRENT_TENANT``, set via
    ``set_current_tenant``) and the tool-execution one
    (``framework.context.tool_context.current_tenant_id``, set via
    ``set_tenant_context``). Tenant-scoped reads such as
    ``ResultCache``/``clear_conversation`` resolve through the latter and fail
    closed (cache miss / skipped purge) when it is unset.

    Endpoints that route through ``set_request_tool_context`` bind both, but the
    ``conversations.py`` cached-result GET and DELETE handlers (and the
    background workers) do not, so binding the tool-context tenant here — the
    single point every authenticated principal already passes through for DB
    tenant binding — keeps the two vars consistent on every authenticated path.
    The per-endpoint ``set_request_tool_context`` call remains valid and
    idempotent on top of this.
    """
    try:
        tenant_name = validate_tenant_name(tenant_name)
    except ValueError as exc:
        raise ApiError(403, ErrorCode.TENANT_IDENTITY_INVALID, invalid_detail) from exc

    try:
        set_current_tenant(tenant_name)
        set_tenant_context(tenant_name)
    except ValueError as exc:
        logger.error(
            f"Failed to set tenant context for tenant {tenant_name}: {redact_text(str(exc), max_chars=500)}",
            event="auth.tenant_context.set_failed",
            data={"tenant_name": tenant_name, "error": redact_text(str(exc), max_chars=500)},
        )
        raise ApiError(
            503, ErrorCode.TENANT_CONTEXT_UNAVAILABLE, "Unable to initialize tenant context for this request."
        ) from exc
    return tenant_name


async def _apply_tenant_service_tier_context() -> None:
    try:
        service_tier = await get_tenant_service_tier()
    except RuntimeError as exc:
        logger.debug(f"Skipping tenant service_tier context: {redact_text(str(exc), max_chars=500)}")
        service_tier = None
    except Exception as exc:  # noqa: BLE001 - service tier context must not block auth fallback paths
        logger.warning(
            f"Failed to load tenant service_tier context, continuing without it: {redact_text(str(exc))}",
            exc_info=True,
            event="auth.service_tier.load_failed",
            data={"error": redact_text(str(exc))},
        )
        service_tier = None
    set_tenant_service_tier(service_tier)


async def _tenant_mapping_scope(
    request: Request | None, principal: AuthPrincipal, selected_scope: ScopeRef | None
) -> ScopeRef | None:
    """Use the root of a provider-validated ancestry for tenant lookup.

    The selected leaf remains on the request for resource authorization. An
    asserted ancestor is never a tenant-routing authority until the configured
    resolver has verified the complete path, including the selected leaf.
    """
    raw_path = _optional_header_value(request, "x-agentflow-scope-path")
    if raw_path is None:
        return selected_scope
    try:
        payload = json.loads(raw_path)
        if selected_scope is None or not isinstance(payload, list) or not 1 <= len(payload) <= 32:
            raise ValueError("invalid scope path")
        path = tuple(
            ScopeRef(provider=item["provider"], scope_type=item["scopeType"], scope_id=item["scopeId"])
            for item in payload
            if isinstance(item, dict) and set(item) == {"provider", "scopeType", "scopeId"}
        )
        if len(path) != len(payload) or path[-1] != selected_scope:
            raise ValueError("scope path must end at the selected scope")
        if any(ref.provider != selected_scope.provider for ref in path):
            raise ValueError("scope path providers must match")
    except (KeyError, TypeError, ValueError) as exc:
        raise ApiError(403, ErrorCode.SCOPE_PATH_INVALID, "Selected scope path header is invalid.") from exc

    if selected_scope.provider != settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER:
        raise ApiError(
            403, ErrorCode.SCOPE_PROVIDER_NOT_FOUND, "Selected scope provider is not configured for scope resolution."
        )

    try:
        resolver = plugin_registry.get_scope_resolver(selected_scope.provider)
        if not isinstance(resolver, ValidatedScopePathResolver):
            raise ValueError("scope resolver cannot validate asserted ancestry")
        validated = await resolver.resolve_validated_scope_path(principal=principal, path=path)
        if tuple(segment.ref for segment in validated.segments) != path:
            raise ValueError("resolved ancestry does not match the requested path")
    except PluginProviderNotFoundError as exc:
        raise ApiError(503, ErrorCode.SCOPE_RESOLVER_UNAVAILABLE, "Scope resolver is unavailable.") from exc
    except Exception as exc:
        raise auth_rejection(exc, status_code=403, detail="Selected scope ancestry could not be verified.") from exc
    return path[0]


def _configured_tenant_mapping_provider_id() -> str:
    return settings.AGENTFLOW_TENANT_MAPPING_PROVIDER.strip() or DEFAULT_PROVIDER_ID


def _tenant_override_mapping_enabled(provider_id: str) -> bool:
    return not is_builtin_provider(provider_id)


async def _resolve_verified_user_tenant_override(
    *,
    request: Request | None,
    identity: PrincipalRef,
    subject: str,
    base_tenant_name: str,
    email: str | None,
    name: str | None,
    claims: dict,
    raw_token: str,
    verified_principal: AuthPrincipal | None = None,
) -> str:
    """Resolve a provider-verified tenant override for scoped admin UI calls."""
    requested_tenant = _optional_identity_header_value(request, TENANT_HEADER)
    if request is None or requested_tenant is None or requested_tenant == base_tenant_name:
        return base_tenant_name

    configured_provider_id = _configured_tenant_mapping_provider_id()
    if not _tenant_override_mapping_enabled(configured_provider_id):
        return base_tenant_name

    try:
        requested_tenant = validate_tenant_name(requested_tenant)
    except ValueError as exc:
        raise ApiError(403, ErrorCode.TENANT_OVERRIDE_INVALID, "Requested tenant override is invalid.") from exc

    selected_scope = _selected_scope_from_headers(request)
    if selected_scope is None:
        raise ApiError(
            403, ErrorCode.TENANT_OVERRIDE_SCOPE_REQUIRED, "Tenant override requires selected scope headers."
        )

    if selected_scope.provider != configured_provider_id:
        raise ApiError(
            403, ErrorCode.TENANT_MAPPER_MISSING, "Selected scope provider is not configured for tenant mapping."
        )

    plugin_principal = verified_principal or AuthPrincipal(
        provider=identity.provider,
        issuer=identity.issuer,
        subject=subject,
        principal_type="user",
        tenant_name=base_tenant_name,
        tenant_id=base_tenant_name,
        user_id=subject,
        email=email,
        display_name=name,
        scopes=tuple(_extract_token_scopes(claims)),
        claims=dict(claims),
        metadata={
            "auth0_user_id": subject,
            "base_tenant_name": base_tenant_name,
            "source_token": raw_token,
        },
    )
    mapping_scope = await _tenant_mapping_scope(request, plugin_principal, selected_scope)
    try:
        provider = plugin_registry.get_tenant_mapping_provider(configured_provider_id)
        mapping = await provider.resolve_tenant_mapping(principal=plugin_principal, scope=mapping_scope)
    except PluginProviderNotFoundError as exc:
        logger.warning(
            f"Tenant mapping provider unavailable for scoped user tenant override: {redact_text(str(exc))}",
            event="auth.tenant_override.provider_unavailable",
            data={"error": redact_text(str(exc))},
        )
        raise ApiError(503, ErrorCode.TENANT_MAPPER_UNAVAILABLE, "Tenant mapping provider is unavailable.") from exc
    except Exception as exc:
        logger.warning(
            f"Scoped user tenant override verification failed: {redact_text(str(exc))}",
            exc_info=True,
            event="auth.tenant_override.verification_failed",
            data={"error": redact_text(str(exc))},
        )
        raise auth_rejection(exc, status_code=403, detail="Requested tenant override could not be verified.") from exc

    if mapping is None or mapping.tenant_name != requested_tenant:
        raise ApiError(
            403, ErrorCode.TENANT_OVERRIDE_DENIED, "Requested tenant override is not authorized for the selected scope."
        )

    return requested_tenant
