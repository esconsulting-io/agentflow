"""Route a bearer token to exactly one verifier and cache the verified result on the request."""

from __future__ import annotations

from typing import Literal

from fastapi import HTTPException, Request
import jwt

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.auth_failures import auth_rejection
from agentflow_core.app.middleware.auth.headers import (
    TENANT_HEADER,
    _optional_identity_header_value,
    _selected_scope_from_headers,
)
from agentflow_core.app.middleware.auth.machine_provider import (
    machine_provider_owns_token,
    verify_machine_provider_token,
)
from agentflow_core.app.middleware.auth.principals import (
    require_encodable_profile,
    validated_provider_principal,
    verified_principal_ref,
)
from agentflow_core.app.middleware.auth.static_keys import verify_static_key_token
from agentflow_core.app.middleware.auth.tenant import (
    _configured_tenant_mapping_provider_id,
    _tenant_mapping_scope,
    _tenant_override_mapping_enabled,
    log_tenant_mapping_failure,
)
from agentflow_core.app.middleware.auth.trust import (
    _matches_configured_auth_service_issuer,
    _unverified_token_claims,
    claimed_static_key_issuer,
    is_machine_credential,
)
from agentflow_core.app.middleware.auth.verifiers import (
    _custom_admin_auth_enabled,
    _custom_machine_auth_enabled,
    _matches_configured_runtime_session_issuer,
    _verify_auth_service_token,
    _verify_machine_token,
    _verify_runtime_session_token,
    _verify_user_token,
)
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import validate_tenant_name
from agentflow_core.error_codes import ErrorCode
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import AuthPrincipal, PluginProviderUnavailableError
from agentflow_core.plugins.registry import PluginProviderNotFoundError, plugin_registry
from agentflow_core.security.redaction import exception_type_names
from agentflow_core.utils.principal_ref import PrincipalRef

logger = get_logger()

_INVALID_ADMIN_IDENTITY = "Invalid admin credentials: the user identity is invalid."

# "machine" is a built-in M2M token and "machine_provider" one an extension verified: only the first has an M2M entry.
TokenKind = Literal["auth_service", "runtime", "machine", "user", "admin_provider", "machine_provider"]

_VERIFIED_TOKEN_STATE = "_verified_token"
_VERIFIED_TOKEN_KIND_STATE = "_verified_token_kind"
_VERIFIED_TOKEN_CLAIMS_STATE = "_verified_token_claims"


def _cached_verified_token(request: Request | None, token: str) -> tuple[TokenKind, dict] | None:
    """Return the request-scoped verified ``(kind, claims)`` for this exact token.

    The cache lives on ``request.state`` (Starlette wraps the shared
    ``scope["state"]`` dict, so a value written by the pure-ASGI rate-limit
    middleware is visible to the FastAPI auth dependency downstream). A cache
    entry is reused ONLY when the stored token string is byte-for-byte the
    token being resolved now; any mismatch (or absent request) verifies fresh.
    """
    if request is None:
        return None
    state = request.state
    cached_token = getattr(state, _VERIFIED_TOKEN_STATE, None)
    if cached_token != token:
        return None
    kind = getattr(state, _VERIFIED_TOKEN_KIND_STATE, None)
    claims = getattr(state, _VERIFIED_TOKEN_CLAIMS_STATE, None)
    if kind is None or not isinstance(claims, dict):
        return None
    return kind, claims


def _store_verified_token(request: Request | None, token: str, kind: TokenKind, claims: dict) -> None:
    """Record a SUCCESSFUL verification on ``request.state`` for later reuse.

    Only ever called after a signed verification succeeds, so a cache hit is
    indistinguishable from a fresh verify. Never records failures.
    """
    if request is None:
        return
    state = request.state
    setattr(state, _VERIFIED_TOKEN_STATE, token)
    setattr(state, _VERIFIED_TOKEN_KIND_STATE, kind)
    setattr(state, _VERIFIED_TOKEN_CLAIMS_STATE, claims)


async def _verify_admin_provider(request: Request | None, token: str) -> dict:
    try:
        provider = plugin_registry.get_admin_auth_provider(settings.AGENTFLOW_ADMIN_AUTH_PROVIDER)
        result: object = await provider.authenticate(token=token, headers=dict(request.headers) if request else None)
    except HTTPException as exc:
        raise exc from None  # The provider's own refusal, without a cause that can quote the token.
    except jwt.InvalidTokenError:  # The provider's own text, which can quote the token, stays out of the chain.
        raise ApiError(401, ErrorCode.ADMIN_CREDENTIALS_INVALID, "Invalid or expired admin credentials.") from None
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote the token or its claims
    except Exception as exc:  # noqa: BLE001 - an extension may raise anything
        raise _admin_provider_unavailable(f"raised {exception_type_names(exc)}") from None
    if result is None:
        raise ApiError(401, ErrorCode.ADMIN_CREDENTIALS_INVALID, "Invalid admin credentials.")
    principal = validated_provider_principal(result)
    if principal is None:
        raise _admin_provider_unavailable(f"returned {type(result).__name__}, not a valid AuthPrincipal")
    if principal.principal_type not in ("user", "admin"):
        raise ApiError(403, ErrorCode.USER_PRINCIPAL_REQUIRED, "A user principal is required.")
    admin_provider_ref(principal)
    require_encodable_profile(principal.display_name, principal.email, invalid_detail=_INVALID_ADMIN_IDENTITY)
    if not principal.tenant_name:
        principal = await _resolve_admin_provider_tenant(request, principal)
    return principal.model_dump()


def _admin_provider_unavailable(failure: str) -> ApiError:
    """Log the provider and what went wrong, never the error's text: it can quote the token or its claims."""
    provider_id = settings.AGENTFLOW_ADMIN_AUTH_PROVIDER
    logger.warning(
        f"Admin auth provider {provider_id} failed: authenticate() {failure}",
        event="auth.admin_provider.failed",
        data={"provider": provider_id, "failure": failure},
    )
    return ApiError(503, ErrorCode.ADMIN_PROVIDER_UNAVAILABLE, "Admin authentication provider is unavailable.")


def admin_provider_ref(principal: AuthPrincipal) -> PrincipalRef:
    """The identity of a provider-verified user, for the principal and its rate-limit bucket."""
    return verified_principal_ref(
        provider=principal.provider,
        issuer=principal.issuer,
        subject=principal.subject,
        kind="human",
        invalid_detail=_INVALID_ADMIN_IDENTITY,
    )


async def _resolve_admin_provider_tenant(request: Request | None, principal: AuthPrincipal) -> AuthPrincipal:
    provider_id = _configured_tenant_mapping_provider_id()
    if not _tenant_override_mapping_enabled(provider_id):
        raise ApiError(403, ErrorCode.ADMIN_TENANT_REQUIRED, "Admin principal requires a verified tenant mapping.")
    scope = _selected_scope_from_headers(request) if request is not None else None
    if scope is None and principal.asserted_scope is not None:
        scope = principal.asserted_scope.leaf
    if scope is not None and scope.provider != provider_id:
        raise ApiError(
            403, ErrorCode.TENANT_MAPPER_MISSING, "Selected scope provider is not configured for tenant mapping."
        )
    scope = await _tenant_mapping_scope(request, principal, scope)
    try:
        provider = plugin_registry.get_tenant_mapping_provider(provider_id)
        mapping = await provider.resolve_tenant_mapping(principal=principal, scope=scope)
    except HTTPException as exc:
        raise exc from None
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote the token
    except Exception as exc:  # noqa: BLE001 - an extension may raise anything
        log_tenant_mapping_failure(provider_id, f"raised {exception_type_names(exc)}")
        if isinstance(exc, (PluginProviderNotFoundError, PluginProviderUnavailableError)):
            raise ApiError(
                503, ErrorCode.TENANT_MAPPER_UNAVAILABLE, "Tenant mapping provider is unavailable."
            ) from None
        raise auth_rejection(exc, status_code=403, detail="Admin tenant mapping could not be verified.") from None
    try:
        if mapping is None or mapping.provider != provider_id or (scope is not None and mapping.scope != scope):
            raise ApiError(403, ErrorCode.ADMIN_TENANT_DENIED, "Admin tenant mapping is not authorized.")
        tenant_name = validate_tenant_name(mapping.tenant_name)
        tenant = {"tenant_name": tenant_name, "tenant_id": mapping.tenant_id or tenant_name}
        mapped = AuthPrincipal.model_validate({**principal.model_dump(), **tenant})
    except (AttributeError, TypeError, ValueError):  # A mapper can return anything.
        log_tenant_mapping_failure(provider_id, f"returned {type(mapping).__name__}, not a valid TenantMapping")
        raise ApiError(403, ErrorCode.TENANT_MAPPING_INVALID, "Admin tenant mapping is invalid.") from None
    requested_tenant = _optional_identity_header_value(request, TENANT_HEADER)
    if requested_tenant is not None and requested_tenant != tenant_name:
        raise ApiError(403, ErrorCode.TENANT_MAPPING_MISMATCH, "Requested tenant does not match the verified mapping.")
    return mapped


async def verify_token_for_request(
    request: Request | None,
    token: str,
    *,
    purpose: Literal["tenant", "user", "principal"] = "tenant",
) -> tuple[TokenKind, dict]:
    """Route credentials once and cache successful verification for this request.

    Native sessions and auth-service tokens always retain their own verifiers,
    and the static-key issuer's tokens go only to the static-key verifier.
    One issuer can issue both user and machine credentials: the Auth0
    client-credentials shape, or the issuer's M2M ``machine_when`` rule, routes a
    token to the machine verifier. The selected verifier checks the signature,
    audience and credential class.

    A custom machine provider replaces the built-in machine verifier and decides
    first which of the remaining tokens it owns, whatever the ``purpose``.
    """
    legacy_user_only = purpose == "user" and not _custom_admin_auth_enabled()
    cached = _cached_verified_token(request, token)
    if cached is not None and not (legacy_user_only and cached[0] == "machine"):
        return cached

    unverified_claims = _unverified_token_claims(token)
    if _matches_configured_runtime_session_issuer(unverified_claims):
        claims = await _verify_runtime_session_token(token, unverified_claims=unverified_claims)
        kind: TokenKind = "runtime"
    elif _matches_configured_auth_service_issuer(unverified_claims):
        claims = await _verify_auth_service_token(token, unverified_claims=unverified_claims)
        kind = "auth_service"
    elif static := claimed_static_key_issuer(unverified_claims):
        claims = verify_static_key_token(token, static)
        kind = "user"
    elif _custom_machine_auth_enabled() and machine_provider_owns_token(token, unverified_claims):
        claims = await verify_machine_provider_token(request, token)
        kind = "machine_provider"
    elif not legacy_user_only and isinstance(unverified_claims, dict) and is_machine_credential(unverified_claims):
        claims = await _verify_machine_token(token)
        kind = "machine"
    elif _custom_admin_auth_enabled():
        claims = await _verify_admin_provider(request, token)
        kind = "admin_provider"
    else:
        claims = await _verify_user_token(token)
        kind = "user"

    _store_verified_token(request, token, kind, claims)
    return kind, claims
