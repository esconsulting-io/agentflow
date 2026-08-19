"""Generic runtime authentication exchange endpoints."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
import time
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
import jwt
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.principal_guards import (
    AGENT_IDENTITY_WRITE_SCOPE,
    BRANDING_WRITE_SCOPE,
    MACHINE_TENANT_ADMIN_SCOPE,
    scope_values_include_scope,
)
from app.middleware.auth0_middleware import (
    RUNTIME_SESSION_TOKEN_USE,
    AuthenticatedPrincipal,
    _runtime_session_audiences,
    _runtime_session_issuers,
    _runtime_session_secret,
)
import config.settings as config_settings
from framework.database.connection import validate_tenant_name
from framework.execution.scoped_runtime import validate_runtime_effective_config
from framework.identity.principal import PrincipalRef, extract_standard_profile_name
from framework.logging.enhanced_logger import get_logger
from framework.plugins.contracts import AuthPrincipal, ScopePath, ScopeRef, TenantMapping
from framework.plugins.registry import PluginProviderNotFoundError, plugin_registry
from framework.services.scoped_config_effective_service import EffectiveScopedConfig, ScopedConfigEffectiveService

logger = get_logger()

router = APIRouter(tags=["auth"])

DEFAULT_RUNTIME_SESSION_SCOPES = ("agentflow:conversations", "agentflow:agent:chat")


class RuntimeScopeRefRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    provider: str | None = None
    scope_type: str = Field(alias="scopeType")
    scope_id: str = Field(alias="scopeId")

    def to_scope_ref(self, *, default_provider: str) -> ScopeRef:
        return ScopeRef(
            provider=(self.provider or default_provider).strip(),
            scope_type=self.scope_type,
            scope_id=self.scope_id,
        )


class RuntimeAuthExchangeRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    token: str | None = None
    scope: RuntimeScopeRefRequest | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class RuntimeAuthExchangeResponse(BaseModel):
    accessToken: str
    tokenType: str = "Bearer"
    expiresAt: int
    scope: str
    tenant: str
    accountId: str | None = None
    authenticated: bool = True
    capabilities: dict[str, bool]
    scopedContext: dict[str, Any]


async def get_scoped_config_effective_service() -> ScopedConfigEffectiveService:
    return ScopedConfigEffectiveService()


def runtime_scoped_context_from_principal(principal: AuthenticatedPrincipal) -> dict[str, Any]:
    """Return runtime scope/config metadata from an authenticated principal."""
    if isinstance(principal.runtime_context, dict) and principal.runtime_context:
        return dict(principal.runtime_context)
    token_claims = getattr(principal, "token_claims", {}) or {}
    runtime_context = token_claims.get("runtime") if isinstance(token_claims, dict) else None
    return dict(runtime_context) if isinstance(runtime_context, dict) else {}


def _bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _headers_dict(headers: Mapping[str, str]) -> dict[str, str]:
    return {str(key): str(value) for key, value in headers.items()}


def _metadata_from_body(body: RuntimeAuthExchangeRequest) -> dict[str, Any]:
    metadata = dict(body.metadata or {})
    for key, value in (body.model_extra or {}).items():
        if value is not None:
            metadata.setdefault(key, value)
    return metadata


def _scope_string(scopes: tuple[str, ...]) -> str:
    return " ".join(scope for scope in scopes if scope)


def _session_scopes(principal: AuthPrincipal) -> tuple[str, ...]:
    raw_scopes = config_settings.settings.AGENTFLOW_RUNTIME_SESSION_SCOPES
    scopes = tuple(item for item in str(raw_scopes or "").split() if item)
    if not scopes:
        scopes = DEFAULT_RUNTIME_SESSION_SCOPES
    return tuple(dict.fromkeys(scopes))


def _runtime_session_ttl_seconds() -> int:
    ttl = config_settings.settings.AGENTFLOW_RUNTIME_SESSION_TTL_SECONDS
    return max(60, int(ttl))


def _account_id(principal: AuthPrincipal) -> str | None:
    metadata = principal.metadata or {}
    for key in ("account_id", "accountId", "product_account_id"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if principal.tenant_id:
        return principal.tenant_id
    return None


def _runtime_principal_metadata(principal: AuthPrincipal) -> dict[str, Any]:
    """Return provider metadata that is safe to embed in a browser session.

    The provider declares which of its own metadata keys are public. Core does
    not interpret provider vocabulary, so a provider that declares nothing
    exposes nothing rather than inheriting another provider's allowlist.
    """
    metadata = dict(principal.metadata or {})
    return {key: metadata[key] for key in principal.public_metadata_keys if key in metadata}


def _principal_payload(principal: AuthPrincipal) -> dict[str, Any]:
    name = _principal_profile(principal)
    return jsonable_encoder(
        {
            "provider": principal.provider,
            "issuer": principal.issuer,
            "subject": principal.subject,
            "principalType": principal.principal_type,
            "tenantName": principal.tenant_name,
            "tenantId": principal.tenant_id,
            "userId": principal.user_id,
            "email": principal.email,
            "displayName": name,
            "scopes": list(principal.scopes),
            "metadata": _runtime_principal_metadata(principal),
        }
    )


def _principal_profile(principal: AuthPrincipal) -> str | None:
    return principal.display_name or extract_standard_profile_name(principal.claims)


def _scope_ref_payload(ref: ScopeRef) -> dict[str, Any]:
    return {
        "provider": ref.provider,
        "scopeType": ref.scope_type,
        "scopeId": ref.scope_id,
    }


def _scope_path_payload(path: ScopePath | None) -> list[dict[str, Any]]:
    if path is None:
        return []
    return [
        jsonable_encoder(
            {
                **_scope_ref_payload(segment.ref),
                "displayName": segment.display_name,
                "description": segment.description,
                "parent": _scope_ref_payload(segment.parent_ref) if segment.parent_ref is not None else None,
                "metadata": dict(segment.metadata or {}),
            }
        )
        for segment in path.segments
    ]


def _tenant_mapping_payload(mapping: TenantMapping | None) -> dict[str, Any] | None:
    if mapping is None:
        return None
    return jsonable_encoder(
        {
            "provider": mapping.provider,
            "scope": _scope_ref_payload(mapping.scope),
            "tenant": mapping.tenant_name,
            "tenantId": mapping.tenant_id,
            "metadata": dict(mapping.metadata or {}),
        }
    )


def _effective_config_payload(effective_config: EffectiveScopedConfig | None) -> dict[str, Any] | None:
    if effective_config is None:
        return None
    try:
        validated_config = validate_runtime_effective_config(effective_config.config)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Runtime effective config violates the settings contract.",
        ) from exc
    has_resource_binding_policy = bool(effective_config.resource_bindings)
    return jsonable_encoder(
        {
            "provider": effective_config.provider,
            "path": [_scope_ref_payload(ref) for ref in effective_config.path],
            "config": validated_config,
            "sources": [asdict(source) for source in effective_config.sources],
            "resourceBindings": [asdict(binding) for binding in effective_config.resource_bindings],
            "resourceBindingSources": [asdict(source) for source in effective_config.resource_binding_sources],
            "effectiveResourceBindings": (
                [asdict(binding) for binding in effective_config.effective_resource_bindings]
                if has_resource_binding_policy
                else None
            ),
            "governedResourceTypes": (
                sorted({binding.resource_type for binding in effective_config.resource_bindings})
                if has_resource_binding_policy
                else None
            ),
        }
    )


def _capabilities(scopes: tuple[str, ...]) -> dict[str, bool]:
    scope_set = set(scopes)
    has_all = "agentflow:*" in scope_set
    can_manage_tenant = has_all or MACHINE_TENANT_ADMIN_SCOPE in scope_set
    return {
        "canManageTenant": can_manage_tenant,
        "canManageBranding": can_manage_tenant or scope_values_include_scope(scopes, BRANDING_WRITE_SCOPE),
        "canManageAgentIdentity": can_manage_tenant or scope_values_include_scope(scopes, AGENT_IDENTITY_WRITE_SCOPE),
        "canChat": has_all or "agentflow:agent:chat" in scope_set,
        "canUseConversations": has_all or "agentflow:conversations" in scope_set,
    }


def _session_principal_type(principal: AuthPrincipal) -> str:
    return "machine" if principal.principal_type in {"machine", "service"} else "user"


def _http_unavailable_from_provider_error(exc: Exception) -> HTTPException:
    logger.error(f"Runtime auth provider configuration failed: {exc}", exc_info=True)
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Runtime authentication provider is not available.",
    )


def _looks_like_provider_configuration_error(exc: Exception) -> bool:
    error_name = type(exc).__name__.lower()
    message = str(exc).lower()
    return (
        "config" in error_name or "not configured" in message or "configuration" in message or " is required" in message
    )


async def _authenticate_runtime_principal(
    *,
    request: Request,
    body: RuntimeAuthExchangeRequest,
    metadata: dict[str, Any],
) -> AuthPrincipal:
    provider_id = config_settings.AGENTFLOW_RUNTIME_AUTH_PROVIDER
    try:
        provider = plugin_registry.get_runtime_auth_provider(provider_id)
    except PluginProviderNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc

    token = (body.token or _bearer_token(request) or "").strip() or None
    try:
        principal = await provider.authenticate(
            token=token,
            headers=_headers_dict(request.headers),
            metadata=metadata,
        )
    except HTTPException:
        raise
    except RuntimeError as exc:
        if _looks_like_provider_configuration_error(exc):
            raise _http_unavailable_from_provider_error(exc) from exc
        logger.warning(f"Runtime authentication failed: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime authentication failed.",
        ) from exc
    except Exception as exc:
        logger.warning(f"Runtime authentication failed: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime authentication failed.",
        ) from exc

    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime authentication failed.",
        )
    return principal


async def _resolve_runtime_context(
    *,
    principal: AuthPrincipal,
    requested_scope: ScopeRef | None,
    effective_service: ScopedConfigEffectiveService,
) -> tuple[str, TenantMapping | None, ScopePath | None, EffectiveScopedConfig | None, list[str]]:
    warnings: list[str] = []
    mapping: TenantMapping | None = None
    try:
        mapping_provider = plugin_registry.get_tenant_mapping_provider(
            config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER
        )
        mapping = await mapping_provider.resolve_tenant_mapping(principal=principal, scope=requested_scope)
    except PluginProviderNotFoundError as exc:
        warnings.append("tenant_mapping_provider_not_configured")
        logger.warning(str(exc))
    except Exception as exc:  # noqa: BLE001 - auth succeeded; tenant fallback remains useful when available
        warnings.append("tenant_mapping_failed")
        logger.warning(f"Runtime tenant mapping failed, falling back when possible: {exc}", exc_info=True)

    tenant_name = (mapping.tenant_name if mapping is not None else principal.tenant_name) or ""
    if not tenant_name.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Runtime authentication succeeded but no AgentFlow tenant mapping was found.",
        )
    try:
        tenant_name = validate_tenant_name(tenant_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Runtime authentication resolved an invalid AgentFlow tenant.",
        ) from exc

    scope_for_resolution = requested_scope or (mapping.scope if mapping is not None else None)
    scope_path: ScopePath | None = None
    if scope_for_resolution is not None:
        try:
            resolver = plugin_registry.get_scope_resolver(config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER)
            scope_path = await resolver.resolve_scope_path(principal=principal, scope=scope_for_resolution)
            if scope_path is None:
                warnings.append("scope_resolution_unavailable")
        except PluginProviderNotFoundError as exc:
            warnings.append("scope_resolver_not_configured")
            logger.warning(str(exc))
        except Exception as exc:  # noqa: BLE001 - return tenant-level session when auth succeeded
            warnings.append("scope_resolution_failed")
            logger.warning(f"Runtime scope resolution failed, returning tenant-level session: {exc}", exc_info=True)

    effective_config: EffectiveScopedConfig | None = None
    if scope_path is not None:
        try:
            effective_config = await effective_service.get_effective_config(
                provider=scope_path.segments[0].ref.provider,
                path=tuple(segment.ref for segment in scope_path.segments),
            )
        except Exception as exc:  # noqa: BLE001 - effective config is observable metadata in this iteration
            warnings.append("effective_config_resolution_failed")
            logger.warning(f"Runtime effective config resolution failed: {exc}", exc_info=True)

    return tenant_name, mapping, scope_path, effective_config, warnings


def _scoped_context(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    mapping: TenantMapping | None,
    scope_path: ScopePath | None,
    effective_config: EffectiveScopedConfig | None,
    warnings: list[str],
) -> dict[str, Any]:
    effective_payload = _effective_config_payload(effective_config)
    fallback_reason = warnings[0] if warnings and scope_path is None else None
    account_id = _account_id(principal)
    return jsonable_encoder(
        {
            "provider": principal.provider,
            "tenant": tenant_name,
            "accountId": account_id,
            "principal": _principal_payload(principal),
            "tenantMapping": _tenant_mapping_payload(mapping),
            "scopePath": _scope_path_payload(scope_path),
            "effectiveConfig": (effective_payload or {}).get("config", {}),
            "effectiveConfigDetail": effective_payload,
            "fallback": {
                "tenantLevel": scope_path is None,
                "reason": fallback_reason,
            },
            "warnings": list(warnings),
            "metadata": _runtime_principal_metadata(principal),
        }
    )


def _issue_runtime_session(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    scoped_context: dict[str, Any],
) -> RuntimeAuthExchangeResponse:
    now = int(time.time())
    expires_at = now + _runtime_session_ttl_seconds()
    scopes = _session_scopes(principal)
    scope_text = _scope_string(scopes)
    account_id = scoped_context.get("accountId") if isinstance(scoped_context, dict) else None
    principal_type = _session_principal_type(principal)
    principal_ref = PrincipalRef(
        provider=principal.provider,
        issuer=principal.issuer,
        subject=principal.subject,
        kind="service" if principal_type == "machine" else "human",
    )
    name = _principal_profile(principal)
    claims = {
        "iss": _runtime_session_issuers()[0],
        "aud": _runtime_session_audiences()[0],
        "iat": now,
        "exp": expires_at,
        "sub": principal.subject,
        "user_id": principal_ref.user_id,
        "principal_provider": principal_ref.provider,
        "principal_issuer": principal_ref.issuer,
        "principal_subject": principal_ref.subject,
        "email": principal.email,
        "name": name,
        "tenant": tenant_name,
        "provider": principal.provider,
        "principal_type": principal_type,
        "token_use": RUNTIME_SESSION_TOKEN_USE,
        "scope": scope_text,
        "permissions": list(scopes),
        "account_id": account_id,
        "runtime": scoped_context,
    }
    access_token = jwt.encode(
        jsonable_encoder(claims),
        _runtime_session_secret(),
        algorithm="HS256",
    )
    return RuntimeAuthExchangeResponse(
        accessToken=access_token,
        expiresAt=expires_at,
        scope=scope_text,
        tenant=tenant_name,
        accountId=str(account_id) if account_id else None,
        capabilities=_capabilities(scopes),
        scopedContext=scoped_context,
    )


@router.post("/auth/runtime/exchange", response_model=RuntimeAuthExchangeResponse)
async def exchange_runtime_auth(
    request: Request,
    body: RuntimeAuthExchangeRequest = Body(default_factory=RuntimeAuthExchangeRequest),
    effective_service: ScopedConfigEffectiveService = Depends(get_scoped_config_effective_service),
) -> RuntimeAuthExchangeResponse:
    """Exchange a plugin-authenticated runtime assertion for an AgentFlow session."""
    metadata = _metadata_from_body(body)
    principal = await _authenticate_runtime_principal(request=request, body=body, metadata=metadata)
    requested_scope = body.scope.to_scope_ref(default_provider=principal.provider) if body.scope is not None else None
    tenant_name, mapping, scope_path, effective_config, warnings = await _resolve_runtime_context(
        principal=principal,
        requested_scope=requested_scope,
        effective_service=effective_service,
    )
    scoped_context = _scoped_context(
        principal=principal,
        tenant_name=tenant_name,
        mapping=mapping,
        scope_path=scope_path,
        effective_config=effective_config,
        warnings=warnings,
    )
    return _issue_runtime_session(
        principal=principal,
        tenant_name=tenant_name,
        scoped_context=scoped_context,
    )
