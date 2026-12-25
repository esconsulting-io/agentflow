"""FastAPI auth dependencies and the pre-auth helpers the rate limiter shares with them."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, SecurityScopes

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.chat_only_access import require_chat_only_route
from agentflow_core.app.middleware.auth.claims import (
    _extract_auth_service_claim,
    _extract_machine_token_tenant,
    _extract_user_token_tenant,
    configured_token_tenant,
)
from agentflow_core.app.middleware.auth.headers import (
    TENANT_HEADER,
    USER_ID_HEADER,
    _require_unpadded_identity_header,
    read_identity_header,
)
from agentflow_core.app.middleware.auth.machine_provider import build_machine_provider_principal, machine_provider_ref
from agentflow_core.app.middleware.auth.principals import (
    AUTH_SERVICE_PROVIDER,
    _auth_service_principal_type,
    _bind_principal_with_budget_identity,
    _build_auth_service_principal,
    _get_machine_principal,
    _principal_ref,
    build_user_principal,
    credential_principal_ref,
)
from agentflow_core.app.middleware.auth.routing import (
    TokenKind,
    _cached_verified_token,
    admin_provider_ref,
    verify_token_for_request,
)
from agentflow_core.app.middleware.auth.runtime_session import _build_runtime_session_principal
from agentflow_core.app.middleware.auth.tenant import _apply_tenant_context, _apply_tenant_service_tier_context
from agentflow_core.app.middleware.auth.trust import m2m_trusted_issuers, user_principal_issuers
from agentflow_core.app.middleware.auth.verifiers import MACHINE_TOKEN_ON_USER_PATH_DETAIL
from agentflow_core.budget import tenant_budget_context
from agentflow_core.config import environment as envvars
from agentflow_core.config.settings import local_development_features_enabled, settings
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import DEFAULT_LOCAL_DEV_SUBJECT, AuthenticatedPrincipal, local_dev_principal_ref
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import AuthPrincipal
from agentflow_core.utils.validation import is_utf8_encodable

logger = get_logger()


security = HTTPBearer(auto_error=False)


async def _get_dev_user(request: Request | None = None) -> AuthenticatedPrincipal:
    """
    Get a mock user for dev mode authentication bypass.

    Returns a consistent dev user for local testing and integration tests.

    Requires ``DEV_TENANT_NAME`` to be set when dev bypass is enabled.
    Override ``DEV_USER_NAME`` and ``DEV_USER_EMAIL`` to customize the
    principal's display name and email.
    """
    tenant_name = envvars.DEV_TENANT_NAME.get()
    user_id = DEFAULT_LOCAL_DEV_SUBJECT
    if request is not None and local_development_features_enabled():
        requested_tenant = read_identity_header(request, TENANT_HEADER)
        if requested_tenant is not None:
            tenant_name = _require_unpadded_identity_header(requested_tenant)
        requested_user_id = read_identity_header(request, USER_ID_HEADER)
        if requested_user_id is not None:
            user_id = _require_unpadded_identity_header(requested_user_id)
    if not tenant_name:
        raise RuntimeError(
            "DEV_TENANT_NAME must be set when DEV_AUTH_BYPASS is enabled. "
            "Set it to the tenant database name the dev principal should target."
        )
    return await _bind_principal_with_budget_identity(
        AuthenticatedPrincipal(
            identity=local_dev_principal_ref(subject=user_id),
            email=envvars.DEV_USER_EMAIL.get("dev@localhost"),
            tenant_name=tenant_name,
            name=envvars.DEV_USER_NAME.get("Dev User"),
            runtime_budget_context=tenant_budget_context(tenant_name),
        )
    )


def is_delegated_principal(principal: AuthenticatedPrincipal) -> bool:
    return principal.delegated_actor is not None


def _require_delegated_principal_scopes(
    principal: AuthenticatedPrincipal,
    required_scopes: tuple[str, ...],
) -> None:
    if not is_delegated_principal(principal):
        return
    if required_scopes and set(required_scopes).issubset(principal.token_scopes):
        return
    detail = "Delegated user token is not authorized for this endpoint."
    if required_scopes:
        detail = f"Delegated user token is missing required scope: {' '.join(required_scopes)}"
    raise ApiError(403, ErrorCode.DELEGATED_SCOPE_REQUIRED, detail)


async def _get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
) -> AuthenticatedPrincipal:
    """Authenticate a user, preserving native session and auth-service policies."""
    # Dev mode bypass:
    # - If no credentials are provided, allow local/dev flows to proceed with a mock user.
    # - If credentials ARE provided, prefer real Auth0-derived identity (dynamic per user).
    if settings.DEV_AUTH_BYPASS and not credentials:
        logger.debug("Dev auth bypass enabled (no credentials) - returning mock dev user")
        dev_user = await _get_dev_user(request)
        _apply_tenant_context(
            dev_user.tenant_name,
            invalid_detail="Dev bypass tenant is invalid.",
        )
        await _apply_tenant_service_tier_context()
        return dev_user

    if not credentials:
        raise ApiError(
            401, ErrorCode.BEARER_TOKEN_REQUIRED, "Authentication required", headers={"WWW-Authenticate": "Bearer"}
        )

    token = credentials.credentials
    kind, claims = await verify_token_for_request(request, token, purpose="user")
    if kind in ("machine", "machine_provider"):
        raise ApiError(403, ErrorCode.MACHINE_TOKEN_FORBIDDEN, MACHINE_TOKEN_ON_USER_PATH_DETAIL)
    if kind == "auth_service":
        return await _build_auth_service_principal(claims, allow_machine=False)
    return await _principal_from_verified(request, token, kind, claims)


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> AuthenticatedPrincipal:
    principal = await _get_current_user(request, credentials)
    _require_delegated_principal_scopes(principal, ())
    require_chat_only_route(principal, request)
    return principal


async def _get_current_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
) -> AuthenticatedPrincipal:
    """
    FastAPI dependency that accepts either a normal user token or a verified
    client-credentials machine token.

    Auth-service tokens carry tenant/user context in claims. Legacy Auth0 M2M
    tokens still require `x-agentflow-tenant` + `x-agentflow-user-id` (the
    `snc-tenant` / `snc-userid` names are also accepted); if they carry a
    tenant claim, it must match the requested tenant header.
    """
    if settings.DEV_AUTH_BYPASS and not credentials:
        logger.debug("Dev auth bypass enabled (no credentials) - returning mock dev user principal")
        dev_user = await _get_dev_user(request)
        _apply_tenant_context(
            dev_user.tenant_name,
            invalid_detail="Dev bypass tenant is invalid.",
        )
        await _apply_tenant_service_tier_context()
        return dev_user

    if not credentials:
        raise ApiError(
            401, ErrorCode.BEARER_TOKEN_REQUIRED, "Authentication required", headers={"WWW-Authenticate": "Bearer"}
        )

    token = credentials.credentials
    kind, claims = await verify_token_for_request(request, token, purpose="principal")
    return await _principal_from_verified(request, token, kind, claims)


async def get_current_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    security_scopes: SecurityScopes = SecurityScopes(),
) -> AuthenticatedPrincipal:
    principal = await _get_current_principal(request, credentials)
    _require_delegated_principal_scopes(principal, tuple(security_scopes.scopes))
    require_chat_only_route(principal, request)
    return principal


async def _principal_from_verified(
    request: Request,
    token: str,
    kind: TokenKind,
    claims: dict,
) -> AuthenticatedPrincipal:
    """Build a ``get_current_principal`` AuthenticatedPrincipal from verified ``(kind, claims)``.

    Single source of truth for the principal-build + post-verify checks shared by
    the fresh-verify and cached-verify paths. Runs the same per-kind checks
    (auth-service ``allow_machine=True`` build, machine header/tenant binding, the
    user missing-``sub`` 401) so a cache hit is indistinguishable from a fresh
    verification.
    """
    if kind == "admin_provider":
        principal = AuthPrincipal.model_validate(claims)
        # Provider identity is authoritative; arbitrary token claim names are not.
        identity_claims = {**principal.claims, "iss": principal.issuer}
        return await build_user_principal(
            identity_claims, raw_token=token, request=request, verified_principal=principal
        )
    if kind == "auth_service":
        return await _build_auth_service_principal(claims, allow_machine=True)
    if kind == "runtime":
        return await _build_runtime_session_principal(claims)
    if kind == "machine":
        return await _get_machine_principal(request, token, claims=claims)
    if kind == "machine_provider":
        return await build_machine_provider_principal(request, claims)

    return await build_user_principal(claims, raw_token=token, request=request)


def _tenant_from_verified_claims(kind: TokenKind, claims: dict) -> str | None:
    if kind in ("admin_provider", "machine_provider"):
        return AuthPrincipal.model_validate(claims).tenant_name
    if kind == "auth_service":
        return _extract_auth_service_claim(claims, "tenant")
    if kind == "runtime":
        tenant = claims.get("tenant")
        return tenant.strip() if isinstance(tenant, str) and tenant.strip() else None
    trusted = m2m_trusted_issuers() if kind == "machine" else user_principal_issuers()
    entry = trusted.entry_for(claims.get("iss"))
    lookup = _extract_machine_token_tenant(claims) if kind == "machine" else _extract_user_token_tenant(claims)
    return configured_token_tenant(
        claims,
        lookup_tenant=lookup,
        entry_tenant_claim=entry.tenant_claim if entry is not None else None,
        machine=kind == "machine",
    )


def cached_rate_limit_subject(request: Request, token: str) -> str | None:
    """Read the signed credential identity after the pre-auth tenant check."""
    cached = _cached_verified_token(request, token)
    if cached is None:
        return None
    kind, claims = cached
    if kind == "runtime":
        # The JWT sub identifies the session. Its signed user_id survives renewal.
        subject = claims.get("user_id")
        return subject if isinstance(subject, str) and subject and is_utf8_encodable(subject) else None
    if kind == "admin_provider":
        return admin_provider_ref(AuthPrincipal.model_validate(claims)).user_id
    if kind == "machine_provider":
        return machine_provider_ref(AuthPrincipal.model_validate(claims)).user_id
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject or subject != subject.strip():
        return None
    try:
        if kind == "auth_service":
            service = _auth_service_principal_type(claims) == "machine"
            return _principal_ref(
                claims=claims,
                provider=AUTH_SERVICE_PROVIDER,
                subject=subject,
                kind="service" if service else "human",
                fallback_issuer=settings.AUTH_SERVICE_ISSUER,
            ).user_id
        # The same provider label the downstream principal gets, so a rate-limit bucket follows the principal ID.
        trusted = m2m_trusted_issuers() if kind == "machine" else user_principal_issuers()
        return credential_principal_ref(
            claims=claims, trusted=trusted, subject=subject, kind="service" if kind == "machine" else "human"
        ).user_id
    except HTTPException:
        return None


async def verified_tenant_from_token(request: Request | None, token: str) -> str | None:
    """Return the tenant from a cryptographically verified bearer token, or None.

    Best-effort identity resolution for pre-auth middleware (e.g. the heavy-route
    rate limiter) that must run before the FastAPI auth dependency. It routes the
    token to the same signed verifier used by ``get_current_principal``
    (auth-service / machine / user) via ``verify_token_for_request``, which also
    records the verified result on ``request.state`` so the downstream auth
    dependency can reuse it instead of re-verifying the identical token. Only
    returns a tenant when signature and expiry verification succeed; verification
    failures and missing or unencodable tenant claims return None so callers fall back to a
    non-spoofable identity instead of trusting attacker-controlled input. It
    performs no tenant-context binding and raises nothing.
    """
    if not isinstance(token, str) or not token.strip():
        return None

    try:
        kind, verified = await verify_token_for_request(request, token)
        tenant = _tenant_from_verified_claims(kind, verified)
    except HTTPException:
        return None
    # Auth refuses such a tenant; the caller needs text it can hash.
    return tenant if tenant is None or is_utf8_encodable(tenant) else None


async def get_optional_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> AuthenticatedPrincipal | None:
    """
    FastAPI dependency to get current user, or None if not authenticated.

    This is useful for endpoints that work both with and without authentication.
    In dev mode (DEV_AUTH_BYPASS=true), returns the mock dev user when no
    credentials are provided; real credentials are preferred when present.

    Args:
        request: Incoming request, used to reuse a request-scoped verified token.
        credentials: HTTP Bearer token credentials

    Returns:
        AuthenticatedPrincipal if authenticated, None otherwise
    """
    # Dev mode bypass only when no real credentials are provided
    if settings.DEV_AUTH_BYPASS and not credentials:
        dev_user = await _get_dev_user(request)
        _apply_tenant_context(
            dev_user.tenant_name,
            invalid_detail="Dev bypass tenant is invalid.",
        )
        await _apply_tenant_service_tier_context()
        return dev_user

    if not credentials:
        return None

    return await get_current_user(request, credentials)
