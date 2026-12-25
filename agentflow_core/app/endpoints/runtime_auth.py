"""Generic runtime authentication exchange endpoints."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from typing import Annotated, Any
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import Response

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.auth_failures import auth_rejection
from agentflow_core.app.authorization import CALLER_OWNED, authorize
from agentflow_core.app.endpoints.principal_guards import (
    AGENT_IDENTITY_WRITE_SCOPE,
    BRANDING_WRITE_SCOPE,
    MACHINE_TENANT_ADMIN_SCOPE,
)
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.budget import BudgetContext
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_session_tokens import RuntimeSessionError
from agentflow_core.extensions import runtime_session_service as runtime_sessions
from agentflow_core.identity.authorization import scope_values_include_scope
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import (
    AuthPrincipal,
    ScopeRef,
)
from agentflow_core.plugins.registry import PluginProviderNotFoundError, plugin_registry
from agentflow_core.scoping.scoped_config_effective_service import (
    ScopedConfigEffectiveService,
)
from agentflow_core.security.redaction import exception_type_names, redact_text
from agentflow_core.utils.json_types import JsonObject

logger = get_logger()

_RUNTIME_SESSION_CODES = {
    400: ErrorCode.RUNTIME_SESSION_PATH_INVALID,
    401: ErrorCode.RUNTIME_AUTHORITY_INVALID,
    403: ErrorCode.RUNTIME_GRANT_DENIED,
    500: ErrorCode.RUNTIME_SETTINGS_INVALID,
}

# Client copy per RuntimeSessionError status; the raiser's detail is logged, never sent.
_RUNTIME_SESSION_FAILURES = {
    400: "The runtime session does not resolve to a valid AgentFlow tenant or scope path.",
    401: "The runtime session's tenant authority is unavailable or no longer matches.",
    403: "The runtime session is not permitted: the requested scope or the principal's grants are not allowed.",
    500: "Runtime session settings are invalid. Contact an administrator.",
}
_RUNTIME_SESSION_UNAVAILABLE = (
    "Runtime sessions are unavailable: the session's tenant, scope or budget context could not be resolved. "
    "Try again, and contact an administrator if it persists."
)


class RuntimeAuthRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RuntimeSessionError as exc:
                logger.warning(
                    "Runtime session request refused",
                    event="runtime_auth.session_refused",
                    data={"status_code": exc.status_code, "reason": redact_text(exc.detail, max_chars=500)},
                )
                raise ApiError(
                    exc.status_code,
                    _RUNTIME_SESSION_CODES.get(exc.status_code, ErrorCode.RUNTIME_SESSION_UNAVAILABLE),
                    _RUNTIME_SESSION_FAILURES.get(exc.status_code, _RUNTIME_SESSION_UNAVAILABLE),
                ) from exc

        return handle


router = APIRouter(tags=["auth"], route_class=RuntimeAuthRoute)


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
    sessionFamily: uuid.UUID | None = None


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
    sessionFamily: uuid.UUID


async def get_scoped_config_effective_service() -> ScopedConfigEffectiveService:
    return ScopedConfigEffectiveService()


def runtime_scoped_context_from_principal(principal: AuthenticatedPrincipal) -> JsonObject:
    """Return runtime scope/config metadata from an authenticated principal."""
    if isinstance(principal.runtime_context, dict) and principal.runtime_context:
        return dict(principal.runtime_context)
    runtime_context = principal.token_claims.get("runtime")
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


def _provider_failure(provider_id: str, exc: Exception) -> dict[str, str]:
    """Log data that names the provider and the exception types, never the text: the provider was handed the token."""
    return {"provider": provider_id, "error_type": exception_type_names(exc)}


def _http_unavailable_from_provider_error(provider_id: str, exc: Exception) -> HTTPException:
    logger.error(
        "Runtime auth provider configuration failed",
        event="runtime_auth.provider.config_failed",
        data=_provider_failure(provider_id, exc),
        exc_info=False,  # error() would add the active traceback.
    )
    return ApiError(503, ErrorCode.RUNTIME_PROVIDER_UNAVAILABLE, "Runtime authentication provider is not available.")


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
        logger.warning("Runtime auth provider is not registered", event="runtime_auth.provider_missing", exc_info=True)
        raise ApiError(
            503, ErrorCode.RUNTIME_PROVIDER_MISSING, "The configured runtime authentication provider is not registered."
        ) from exc

    token = (body.token or _bearer_token(request) or "").strip() or None
    try:
        principal = await provider.authenticate(
            token=token,
            headers=_headers_dict(request.headers),
            metadata=metadata,
        )
    except HTTPException as exc:
        raise exc from None  # The provider's own refusal, without a cause that can quote the token.
    # Neither the logs nor the chains below keep the provider's error text: it can quote the token.
    except RuntimeError as exc:
        if _looks_like_provider_configuration_error(exc):
            raise _http_unavailable_from_provider_error(provider_id, exc) from None
        logger.warning(
            "Runtime authentication failed",
            event="runtime_auth.authenticate.rejected",
            data=_provider_failure(provider_id, exc),
        )
        raise auth_rejection(
            exc,
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime authentication failed.",
        ) from None
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote the token
    except Exception as exc:  # noqa: BLE001 - an extension may raise anything
        logger.warning(
            "Runtime authentication failed",
            event="runtime_auth.authenticate.failed",
            data=_provider_failure(provider_id, exc),
        )
        raise auth_rejection(
            exc,
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime authentication failed.",
        ) from None

    if principal is None:
        raise ApiError(401, ErrorCode.RUNTIME_AUTH_FAILED, "Runtime authentication failed.")
    return principal


def _exchange_response(result: runtime_sessions.RuntimeSessionResult) -> RuntimeAuthExchangeResponse:
    return RuntimeAuthExchangeResponse(
        **result.model_dump(),
        capabilities=_capabilities(tuple(result.scope.split())),
    )


def _refresh_principal(
    current_principal: AuthenticatedPrincipal,
) -> tuple[AuthPrincipal, dict[str, Any], BudgetContext, uuid.UUID]:
    """Recover refresh authority from a verified, live runtime snapshot."""

    if not current_principal.is_runtime_session:
        raise ApiError(401, ErrorCode.RUNTIME_SESSION_REQUIRED, "A live runtime session is required.")
    if current_principal.is_machine:
        raise ApiError(
            403, ErrorCode.MACHINE_REEXCHANGE_REQUIRED, "Machine runtime sessions require external re-exchange."
        )
    scoped_context = runtime_scoped_context_from_principal(current_principal)
    raw_principal = scoped_context.get("principal")
    if not isinstance(raw_principal, dict):
        raise ApiError(401, ErrorCode.RUNTIME_IDENTITY_MISSING, "Runtime session identity is unavailable.")
    raw_metadata = raw_principal.get("metadata")
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    raw_scopes = raw_principal.get("scopes")
    if not isinstance(raw_scopes, list) or not all(isinstance(scope, str) for scope in raw_scopes):
        raise ApiError(401, ErrorCode.RUNTIME_IDENTITY_INVALID, "Runtime session identity is invalid.")
    try:
        principal = AuthPrincipal.model_validate(
            {
                "provider": raw_principal.get("provider"),
                "issuer": raw_principal.get("issuer"),
                "subject": raw_principal.get("subject"),
                "principal_type": raw_principal.get("principalType"),
                "tenant_name": raw_principal.get("tenantName"),
                "tenant_id": raw_principal.get("tenantId"),
                "user_id": raw_principal.get("userId"),
                "email": raw_principal.get("email"),
                "display_name": raw_principal.get("displayName"),
                "scopes": tuple(raw_scopes),
                "metadata": metadata,
                "public_metadata_keys": tuple(metadata),
                "runtime_metadata_keys": tuple(metadata),
            }
        )
        session_family = uuid.UUID(str(current_principal.token_claims["session_family"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ApiError(401, ErrorCode.RUNTIME_IDENTITY_INVALID, "Runtime session identity is invalid.") from exc
    budget_context = current_principal.runtime_budget_context
    if budget_context is None:
        raise ApiError(401, ErrorCode.RUNTIME_BUDGET_MISSING, "Runtime session budget authority is unavailable.")
    return principal, scoped_context, budget_context, session_family


@router.post("/auth/runtime/exchange", response_model=RuntimeAuthExchangeResponse)
async def exchange_runtime_auth(
    request: Request,
    body: Annotated[RuntimeAuthExchangeRequest, Body(default_factory=RuntimeAuthExchangeRequest)],
    effective_service: Annotated[ScopedConfigEffectiveService, Depends(get_scoped_config_effective_service)],
) -> RuntimeAuthExchangeResponse:
    """Exchange a plugin-authenticated runtime assertion for an AgentFlow session."""
    metadata = _metadata_from_body(body)
    principal = await _authenticate_runtime_principal(request=request, body=body, metadata=metadata)
    try:
        requested_scope = (
            body.scope.to_scope_ref(default_provider=principal.provider) if body.scope is not None else None
        )
    except ValueError as exc:
        raise ApiError(
            400,
            ErrorCode.SCOPE_REFERENCE_INVALID,
            "Scope reference values must be non-empty without leading or trailing whitespace.",
        ) from exc
    (
        tenant_name,
        mapping,
        scope_path,
        effective_config,
        budget_context,
        warnings,
    ) = await runtime_sessions.resolve_runtime_context(
        principal=principal,
        requested_scope=requested_scope,
        effective_service=effective_service,
    )
    scoped_context = runtime_sessions.build_runtime_scoped_context(
        principal=principal,
        tenant_name=tenant_name,
        mapping=mapping,
        scope_path=scope_path,
        effective_config=effective_config,
        budget_context=budget_context,
        warnings=warnings,
    )
    return _exchange_response(
        await runtime_sessions.issue_runtime_session(
            principal=principal,
            tenant_name=tenant_name,
            scoped_context=scoped_context,
            session_family=body.sessionFamily,
            profile_observed_at=datetime.now(timezone.utc),
        )
    )


@router.post(
    "/auth/runtime/refresh",
    response_model=RuntimeAuthExchangeResponse,
    responses={403: {"description": "Machine runtime sessions require external re-exchange."}},
    # _refresh_principal keeps its 401 (no live runtime session) / 403 (machine session) checks in the handler.
    dependencies=[authorize(CALLER_OWNED)],
)
async def refresh_runtime_auth(
    current_principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    effective_service: Annotated[ScopedConfigEffectiveService, Depends(get_scoped_config_effective_service)],
) -> RuntimeAuthExchangeResponse:
    """Revalidate mapped tenant and scope authority, then rotate a live user session.

    The upstream identity assertion is intentionally not persisted, so refresh
    does not re-authenticate the user at the identity provider. Deployments that
    require an absolute IdP liveness boundary must force periodic re-exchange.
    """

    principal, prior_scoped_context, _prior_budget_context, session_family = _refresh_principal(current_principal)
    raw_scope_path = prior_scoped_context.get("scopePath")
    if not isinstance(raw_scope_path, list):
        raise ApiError(401, ErrorCode.RUNTIME_SCOPE_MISSING, "Runtime session scope authority is unavailable.")
    requested_scope: ScopeRef | None = None
    if raw_scope_path:
        try:
            raw_leaf = raw_scope_path[-1]
            if not isinstance(raw_leaf, dict):
                raise ValueError("scope leaf must be an object")
            requested_scope = RuntimeScopeRefRequest.model_validate(
                {
                    "provider": raw_leaf.get("provider"),
                    "scopeType": raw_leaf.get("scopeType"),
                    "scopeId": raw_leaf.get("scopeId"),
                }
            ).to_scope_ref(default_provider=principal.provider)
        except (TypeError, ValueError) as exc:
            raise ApiError(401, ErrorCode.RUNTIME_SCOPE_INVALID, "Runtime session scope authority is invalid.") from exc

    (
        tenant_name,
        mapping,
        scope_path,
        effective_config,
        budget_context,
        warnings,
    ) = await runtime_sessions.resolve_runtime_context(
        principal=principal,
        requested_scope=requested_scope,
        effective_service=effective_service,
        mapping_failure_is_fatal=not raw_scope_path,
        require_tenant_mapping=prior_scoped_context.get("tenantMapping") is not None,
    )
    if tenant_name != current_principal.tenant_name:
        raise ApiError(401, ErrorCode.RUNTIME_TENANT_CHANGED, "Runtime session tenant authority changed.")
    scoped_context = runtime_sessions.build_runtime_scoped_context(
        principal=principal,
        tenant_name=tenant_name,
        mapping=mapping,
        scope_path=scope_path,
        effective_config=effective_config,
        budget_context=budget_context,
        warnings=warnings,
    )
    return _exchange_response(
        await runtime_sessions.issue_runtime_session(
            principal=principal,
            tenant_name=tenant_name,
            scoped_context=scoped_context,
            session_family=session_family,
        )
    )
