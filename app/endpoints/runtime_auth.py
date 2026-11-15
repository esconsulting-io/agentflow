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

from app.endpoints.principal_guards import (
    AGENT_IDENTITY_WRITE_SCOPE,
    BRANDING_WRITE_SCOPE,
    MACHINE_TENANT_ADMIN_SCOPE,
    scope_values_include_scope,
)
from app.middleware.auth0_middleware import (
    RUNTIME_SESSION_TOKEN_USE,
    AuthenticatedPrincipal,
    get_current_principal,
)
import config.settings as config_settings
from framework.budget import BudgetContext
from framework.database.connection import get_database
from framework.execution.runtime_session_tokens import RuntimeSessionError
from framework.knowledge_bases.registry import list_unbound_knowledge_base_ids
from framework.logging.enhanced_logger import get_logger
from framework.plugins.contracts import (
    AuthPrincipal,
    ScopeRef,
)
from framework.plugins.registry import PluginProviderNotFoundError, plugin_registry
from framework.services import runtime_session_service as runtime_sessions
from framework.services.scoped_config_effective_service import (
    ScopedConfigEffectiveService,
)

logger = get_logger()


class RuntimeAuthRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RuntimeSessionError as exc:
                raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

        return handle


router = APIRouter(tags=["auth"], route_class=RuntimeAuthRoute)

RuntimeKnowledgeBaseCatalogLoader = Callable[[], Awaitable[list[str]]]


def get_runtime_knowledge_base_catalog_loader() -> RuntimeKnowledgeBaseCatalogLoader:
    async def load() -> list[str]:
        return await list_unbound_knowledge_base_ids(await get_database())

    return load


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


def _exchange_response(result: runtime_sessions.RuntimeSessionResult) -> RuntimeAuthExchangeResponse:
    return RuntimeAuthExchangeResponse(
        **result.model_dump(),
        capabilities=_capabilities(tuple(result.scope.split())),
    )


def _refresh_principal(
    current_principal: AuthenticatedPrincipal,
) -> tuple[AuthPrincipal, dict[str, Any], BudgetContext, uuid.UUID]:
    """Recover refresh authority from a verified, live runtime snapshot."""

    if current_principal.token_use != RUNTIME_SESSION_TOKEN_USE:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A live runtime session is required.",
        )
    if current_principal.principal_kind == "service":
        raise HTTPException(status_code=403, detail="Machine runtime sessions require external re-exchange.")
    scoped_context = runtime_scoped_context_from_principal(current_principal)
    raw_principal = scoped_context.get("principal")
    if not isinstance(raw_principal, dict):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime session identity is unavailable.",
        )
    raw_metadata = raw_principal.get("metadata")
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    raw_scopes = raw_principal.get("scopes")
    if not isinstance(raw_scopes, list) or not all(isinstance(scope, str) for scope in raw_scopes):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime session identity is invalid.",
        )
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
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime session identity is invalid.",
        ) from exc
    budget_context = current_principal.runtime_budget_context
    if budget_context is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime session budget authority is unavailable.",
        )
    return principal, scoped_context, budget_context, session_family


@router.post("/auth/runtime/exchange", response_model=RuntimeAuthExchangeResponse)
async def exchange_runtime_auth(
    request: Request,
    body: Annotated[RuntimeAuthExchangeRequest, Body(default_factory=RuntimeAuthExchangeRequest)],
    effective_service: Annotated[ScopedConfigEffectiveService, Depends(get_scoped_config_effective_service)],
    knowledge_base_catalog_loader: Annotated[
        RuntimeKnowledgeBaseCatalogLoader, Depends(get_runtime_knowledge_base_catalog_loader)
    ],
) -> RuntimeAuthExchangeResponse:
    """Exchange a plugin-authenticated runtime assertion for an AgentFlow session."""
    metadata = _metadata_from_body(body)
    principal = await _authenticate_runtime_principal(request=request, body=body, metadata=metadata)
    try:
        requested_scope = (
            body.scope.to_scope_ref(default_provider=principal.provider) if body.scope is not None else None
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Scope reference values must be non-empty without leading or trailing whitespace.",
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
        knowledge_base_catalog_loader=knowledge_base_catalog_loader,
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
)
async def refresh_runtime_auth(
    current_principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    effective_service: Annotated[ScopedConfigEffectiveService, Depends(get_scoped_config_effective_service)],
    knowledge_base_catalog_loader: Annotated[
        RuntimeKnowledgeBaseCatalogLoader, Depends(get_runtime_knowledge_base_catalog_loader)
    ],
) -> RuntimeAuthExchangeResponse:
    """Revalidate mapped tenant and scope authority, then rotate a live user session.

    The upstream identity assertion is intentionally not persisted, so refresh
    does not re-authenticate the user at the identity provider. Deployments that
    require an absolute IdP liveness boundary must force periodic re-exchange.
    """

    principal, prior_scoped_context, _prior_budget_context, session_family = _refresh_principal(current_principal)
    raw_scope_path = prior_scoped_context.get("scopePath")
    if not isinstance(raw_scope_path, list):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime session scope authority is unavailable.",
        )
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
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Runtime session scope authority is invalid.",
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
        knowledge_base_catalog_loader=knowledge_base_catalog_loader,
        mapping_failure_is_fatal=not raw_scope_path,
        require_tenant_mapping=prior_scoped_context.get("tenantMapping") is not None,
    )
    if tenant_name != current_principal.tenant_name:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime session tenant authority changed.",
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
            session_family=session_family,
        )
    )
