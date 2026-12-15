"""
Auth0 JWT authentication middleware for FastAPI.

This middleware verifies Auth0 JWTs and resolves request principals from
verified JWT claims. Machine principals also require explicit tenant/user
headers.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Literal, TypedDict
import uuid

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, SecurityScopes
import jwt

from app.api_errors import ApiError
from app.auth_failures import auth_rejection
from app.scope_headers import (
    IncompleteSelectedScopeHeaders,
    InvalidSelectedScopeHeaders,
    selected_scope_ref_from_headers,
)
from config import environment as envvars
from config.settings import (
    AUTH0_CLAIM_KEY,
    AUTH0_CLAIM_NAMESPACE,
    AUTH0_LEGACY_CLAIM_KEY,
    AUTH0_LEGACY_CLAIM_NAMESPACES,
    local_development_features_enabled,
    settings,
    settings as config_settings,
)
from framework.budget import BudgetContext, tenant_budget_context
from framework.budget.contributed_context import attach_budget_guardrail_identity
from framework.context.tool_context import set_auth_principal, set_tenant_context
from framework.database.connection import get_database, set_current_tenant, validate_tenant_name
from framework.error_codes import ErrorCode
from framework.execution.runtime_session_tokens import (
    RUNTIME_SESSION_TOKEN_USE,
    RuntimeSessionError,
    runtime_session_audiences as _runtime_session_audiences,
    runtime_session_issuers as _runtime_session_issuers,
    runtime_session_secret,
)
from framework.execution.runtime_sessions import (
    RuntimeSessionReplayError,
    load_runtime_snapshot_in_session,
    runtime_principal_key,
)
from framework.execution.scoped_runtime import runtime_resource_decisions, validate_runtime_effective_config
from framework.identity.display import extract_standard_profile_name
from framework.identity.plugin_adapter import to_plugin_auth_principal
from framework.identity.principal import (
    DEFAULT_LOCAL_DEV_SUBJECT,
    AuthenticatedPrincipal,
    DelegatedActor,
    local_dev_principal_ref,
    parse_token_use,
)
from framework.llm.http_client import fetch_jwks
from framework.llm.service_tier import set_tenant_service_tier
from framework.observability.enhanced_logger import get_logger
from framework.plugins.contracts import (
    AuthPrincipal,
    AuthPrincipal as PluginAuthPrincipal,
    PluginProviderUnavailableError,
    ScopeRef,
    ValidatedScopePathResolver,
)
from framework.plugins.registry import (
    DEFAULT_PROVIDER_ID,
    PluginProviderNotFoundError,
    is_builtin_provider,
    plugin_registry,
)
from framework.security.jwks import AsyncJwksCache
from framework.security.jwks_clients import jwks_clients as _jwks
from framework.security.redaction import redact_text
from framework.settings.tenant_config_service import get_tenant_service_tier
from framework.utils.principal_ref import PrincipalRef
from framework.utils.validation import is_exact_str

logger = get_logger()

MACHINE_TOKEN_CLASSIFICATION_DETAIL = "Bearer token is not a client-credentials machine token."
MACHINE_TOKEN_ON_USER_PATH_DETAIL = "Bearer token is a client-credentials machine token."
AUTH_SERVICE_USER_EXCHANGE_TOKEN_USE = "user_exchange"


security = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class IdentityHeader:
    """A request identity header, read under its AgentFlow name or its accepted ``snc-*`` alias."""

    name: str
    alias: str


@dataclass(frozen=True)
class IdentityHeaderValue:
    """The raw value of an identity header and the header name the caller sent it under."""

    sent_as: str
    value: str


TENANT_HEADER = IdentityHeader(name="x-agentflow-tenant", alias="snc-tenant")
USER_ID_HEADER = IdentityHeader(name="x-agentflow-user-id", alias="snc-userid")


@dataclass(frozen=True)
class Auth0TrustEntry:
    issuer: str
    audiences: tuple[str, ...]


@dataclass(frozen=True)
class AuthServiceTrustConfig:
    issuer: str
    audiences: tuple[str, ...]
    jwks_url: str


def _normalize_claim_namespace(namespace: str) -> str:
    """Normalize claim namespace prefixes for robust key parsing.

    Auth0 custom claim keys are typically shaped like:
    ``https://example.com/tenant``.
    Operators sometimes configure ``AUTH0_CLAIM_NAMESPACE`` without a
    trailing slash. Normalize the runtime prefix to always include one,
    while still supporting the raw configured value for backward-compatible
    parsing in case existing tokens used the unsuffixed form.
    """
    cleaned = namespace.strip()
    if not cleaned:
        return ""
    return cleaned if cleaned.endswith("/") else f"{cleaned}/"


AUTH0_KEY_PREFIX = _normalize_claim_namespace(AUTH0_CLAIM_NAMESPACE)


def _claim_prefixes() -> tuple[str, ...]:
    """Return distinct claim namespace prefixes (longest-first)."""
    prefixes: list[str] = []
    for prefix in (AUTH0_KEY_PREFIX, AUTH0_CLAIM_NAMESPACE.strip(), *AUTH0_LEGACY_CLAIM_NAMESPACES):
        if prefix and prefix not in prefixes:
            prefixes.append(prefix)
    return tuple(sorted(prefixes, key=len, reverse=True))


def _require_unpadded_header(value: str | None, *, header_name: str) -> str:
    """Require a non-empty header without repairing its identity."""
    if not is_exact_str(value):
        raise ApiError(
            403, ErrorCode.IDENTITY_HEADER_INVALID, f"{header_name} header must be a non-empty string without padding."
        )
    return value


def read_identity_header(request: Request | None, header: IdentityHeader) -> IdentityHeaderValue | None:
    """Return the raw identity header value sent under ``header.name`` or ``header.alias``.

    Both names may be sent together only with byte-identical values; differing values are
    rejected with 400 because the caller's intended identity is ambiguous.
    """
    if request is None:
        return None
    named_value = request.headers.get(header.name)
    alias_value = request.headers.get(header.alias)
    if named_value is not None and alias_value is not None and named_value != alias_value:
        raise ApiError(
            400,
            ErrorCode.IDENTITY_HEADER_CONFLICT,
            f"Conflicting {header.name} and {header.alias} headers: send one value under {header.name}.",
        )
    if named_value is not None:
        return IdentityHeaderValue(sent_as=header.name, value=named_value)
    if alias_value is not None:
        return IdentityHeaderValue(sent_as=header.alias, value=alias_value)
    return None


def _require_unpadded_identity_header(header: IdentityHeaderValue) -> str:
    return _require_unpadded_header(header.value, header_name=header.sent_as)


def _optional_identity_header_value(request: Request | None, header: IdentityHeader) -> str | None:
    sent = read_identity_header(request, header)
    if sent is None or not sent.value.strip():
        return None
    return sent.value.strip()


def _issuer_cache_key(issuer: str) -> str:
    return issuer.strip().rstrip("/")


def _parse_auth_service_audiences(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    audiences = tuple(item for item in raw.replace(",", " ").replace(";", " ").split() if item)
    return audiences


def _auth_service_jwks_url_for_issuer(issuer: str) -> str:
    return f"{issuer.strip().rstrip('/')}/.well-known/jwks.json"


def _get_auth_service_trust_config() -> AuthServiceTrustConfig:
    issuer = (settings.AUTH_SERVICE_ISSUER or "").strip()
    audiences = _parse_auth_service_audiences(settings.AUTH_SERVICE_AUDIENCE)
    if not issuer or not audiences:
        raise ApiError(503, ErrorCode.AUTH_SERVICE_UNCONFIGURED, "Auth-service token verification is not configured.")
    jwks_url = (settings.AUTH_SERVICE_JWKS_URL or "").strip()
    if not jwks_url:
        jwks_url = _auth_service_jwks_url_for_issuer(issuer)
    return AuthServiceTrustConfig(issuer=issuer, audiences=audiences, jwks_url=jwks_url)


def _unverified_token_claims(token: str) -> dict | None:
    try:
        claims = jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_aud": False,
                "verify_iss": False,
            },
        )
    except jwt.InvalidTokenError:
        return None
    return claims if isinstance(claims, dict) else None


def _matches_configured_auth_service_issuer(claims: dict | None) -> bool:
    if not isinstance(claims, dict):
        return False
    configured_issuer = (settings.AUTH_SERVICE_ISSUER or "").strip()
    if not configured_issuer:
        return False
    token_issuer = str(claims.get("iss") or "").strip()
    return bool(token_issuer and _issuer_cache_key(token_issuer) == _issuer_cache_key(configured_issuer))


def _runtime_session_secret() -> str:
    try:
        return runtime_session_secret()
    except RuntimeSessionError as exc:
        logger.warning("Runtime session secret unavailable", event="auth.runtime_session_secret_missing", exc_info=True)
        raise ApiError(
            exc.status_code,
            ErrorCode.RUNTIME_VERIFIER_UNCONFIGURED,
            "Runtime session token verification is not configured.",
        ) from exc


def _matches_configured_runtime_session_issuer(claims: dict | None) -> bool:
    if not isinstance(claims, dict):
        return False
    token_issuer = str(claims.get("iss") or "").strip()
    token_use = str(claims.get("token_use") or "").strip()
    if token_use != RUNTIME_SESSION_TOKEN_USE:
        return False
    token_issuer_key = _issuer_cache_key(token_issuer)
    return bool(
        token_issuer_key and any(token_issuer_key == _issuer_cache_key(issuer) for issuer in _runtime_session_issuers())
    )


def _parse_trusted_issuer_audiences(raw: str | None, *, setting_name: str) -> list[Auth0TrustEntry]:
    """Parse issuer-bound audience entries from ``issuer|audience[;audience]`` CSV."""
    if not raw:
        return []

    entries: list[Auth0TrustEntry] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        issuer, separator, audience_blob = item.partition("|")
        issuer = issuer.strip()
        audiences = tuple(audience for audience in audience_blob.replace(";", " ").split() if audience)
        if not separator or not issuer or not audiences:
            raise ApiError(
                503, ErrorCode.ISSUER_CONFIG_INVALID, f"{setting_name} must use issuer|audience[;audience] entries."
            )
        entries.append(Auth0TrustEntry(issuer=issuer, audiences=audiences))
    return entries


def _get_m2m_trust_entries() -> list[Auth0TrustEntry]:
    return _parse_trusted_issuer_audiences(
        settings.AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES,
        setting_name="AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES",
    )


def _get_user_trust_entries() -> list[Auth0TrustEntry]:
    return _parse_trusted_issuer_audiences(
        settings.AUTH0_USER_TRUSTED_ISSUER_AUDIENCES,
        setting_name="AUTH0_USER_TRUSTED_ISSUER_AUDIENCES",
    )


def _get_jwks_client_for_issuer(issuer: str) -> AsyncJwksCache:
    issuer = _issuer_cache_key(issuer)
    cached = _jwks.by_key.get(issuer)
    if cached is None:
        # Known kids are served from memory; an unknown kid (key rotation) refreshes the set, rate-limited.
        cached = _jwks.by_key[issuer] = AsyncJwksCache(f"{issuer}/.well-known/jwks.json", fetch=fetch_jwks)
    return cached


def _get_jwks_client_for_url(jwks_url: str) -> AsyncJwksCache:
    cache_key = f"jwks:{jwks_url.strip()}"
    cached = _jwks.by_key.get(cache_key)
    if cached is None:
        cached = _jwks.by_key[cache_key] = AsyncJwksCache(jwks_url.strip(), fetch=fetch_jwks)
    return cached


def _is_machine_token_payload(payload: dict) -> bool:
    grant_type = str(payload.get("gty") or "").strip().lower()
    subject = str(payload.get("sub") or "").strip().lower()
    return grant_type in {"client-credentials", "client_credentials"} or subject.endswith("@clients")


async def _verify_token_against_trust_entries(
    token: str,
    *,
    trust_entries: list[Auth0TrustEntry],
    principal_label: Literal["machine", "user"],
) -> dict:
    if principal_label == "user" and _custom_admin_auth_enabled():
        raise ApiError(401, ErrorCode.LEGACY_USER_AUTH_DISABLED, "Direct legacy user authentication is disabled.")
    if principal_label == "machine" and not config_settings.AGENTFLOW_LEGACY_M2M_AUTH_ENABLED:
        raise ApiError(401, ErrorCode.LEGACY_MACHINE_AUTH_DISABLED, "Direct legacy machine authentication is disabled.")
    if not trust_entries:
        raise ApiError(
            503, ErrorCode.TOKEN_TRUST_MISSING, f"{principal_label.title()} token verification is not configured."
        )

    unverified_claims = jwt.decode(
        token,
        options={
            "verify_signature": False,
            "verify_exp": False,
            "verify_aud": False,
            "verify_iss": False,
        },
    )
    if not isinstance(unverified_claims, dict):
        raise ApiError(401, ErrorCode.TOKEN_PAYLOAD_INVALID, f"Invalid {principal_label} token payload")

    token_issuer = str(unverified_claims.get("iss") or "").strip()
    if not token_issuer:
        raise ApiError(401, ErrorCode.TOKEN_ISSUER_INVALID, f"Invalid {principal_label} token")

    token_issuer_key = _issuer_cache_key(token_issuer)
    entry = next(
        (candidate for candidate in trust_entries if _issuer_cache_key(candidate.issuer) == token_issuer_key),
        None,
    )
    if entry is None:
        raise ApiError(401, ErrorCode.TOKEN_ISSUER_INVALID, f"Invalid {principal_label} token")

    jwks_client = _get_jwks_client_for_issuer(entry.issuer)
    signing_key = await jwks_client.signing_key(token)
    claims = jwt.decode(
        token,
        signing_key.key,
        algorithms=settings.AUTH0_ALGORITHMS,
        audience=list(entry.audiences),
        issuer=token_issuer,
    )
    if not isinstance(claims, dict):
        raise ApiError(401, ErrorCode.TOKEN_PAYLOAD_INVALID, f"Invalid {principal_label} token payload")
    return claims


async def _verify_auth_service_token(token: str, *, unverified_claims: dict | None = None) -> dict:
    trust_config = _get_auth_service_trust_config()
    claims_hint = unverified_claims if isinstance(unverified_claims, dict) else _unverified_token_claims(token)
    token_issuer = str((claims_hint or {}).get("iss") or "").strip()
    if not token_issuer or _issuer_cache_key(token_issuer) != _issuer_cache_key(trust_config.issuer):
        raise ApiError(401, ErrorCode.AUTH_SERVICE_TOKEN_INVALID, "Invalid auth-service token")

    try:
        jwks_client = _get_jwks_client_for_url(trust_config.jwks_url)
        signing_key = await jwks_client.signing_key(token)
        verified_claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=settings.AUTH_SERVICE_ALGORITHMS,
            audience=list(trust_config.audiences),
            issuer=token_issuer,
        )
    except HTTPException:
        raise
    except jwt.ExpiredSignatureError:
        raise ApiError(401, ErrorCode.AUTH_SERVICE_TOKEN_EXPIRED, "Auth-service token has expired") from None
    except jwt.InvalidTokenError as exc:
        raise ApiError(401, ErrorCode.AUTH_SERVICE_TOKEN_INVALID, "Invalid auth-service token") from exc
    except Exception as exc:
        logger.error(
            f"Auth-service token verification failed: {redact_text(str(exc), max_chars=500)}",
            event="auth.service_token.verification_failed",
            data={"error": redact_text(str(exc), max_chars=500)},
        )
        raise ApiError(
            503, ErrorCode.AUTH_SERVICE_VERIFICATION_UNAVAILABLE, "Unable to verify auth-service token at this time."
        ) from exc

    if not isinstance(verified_claims, dict):
        raise ApiError(401, ErrorCode.AUTH_SERVICE_PAYLOAD_INVALID, "Invalid auth-service token payload")
    return verified_claims


async def _verify_runtime_session_token(token: str, *, unverified_claims: dict | None = None) -> dict:
    claims_hint = unverified_claims if isinstance(unverified_claims, dict) else _unverified_token_claims(token)
    if not _matches_configured_runtime_session_issuer(claims_hint):
        raise ApiError(401, ErrorCode.RUNTIME_TOKEN_INVALID, "Invalid runtime session token")

    token_issuer = str((claims_hint or {}).get("iss") or "").strip()
    try:
        verified_claims = jwt.decode(
            token,
            _runtime_session_secret(),
            algorithms=["HS256"],
            audience=list(_runtime_session_audiences()),
            issuer=token_issuer,
        )
    except jwt.ExpiredSignatureError:
        raise ApiError(401, ErrorCode.RUNTIME_TOKEN_EXPIRED, "Runtime session token has expired") from None
    except jwt.InvalidTokenError as exc:
        raise ApiError(401, ErrorCode.RUNTIME_TOKEN_INVALID, "Invalid runtime session token") from exc

    if not isinstance(verified_claims, dict):
        raise ApiError(401, ErrorCode.RUNTIME_PAYLOAD_INVALID, "Invalid runtime session token payload")
    return verified_claims


async def _verify_machine_token(token: str) -> dict:
    try:
        claims = await _verify_token_against_trust_entries(
            token,
            trust_entries=_get_m2m_trust_entries(),
            principal_label="machine",
        )
    except HTTPException:
        raise
    except jwt.ExpiredSignatureError:
        raise ApiError(401, ErrorCode.MACHINE_TOKEN_EXPIRED, "Machine token has expired") from None
    except jwt.InvalidTokenError as exc:
        raise ApiError(401, ErrorCode.MACHINE_TOKEN_INVALID, "Invalid machine token") from exc
    except Exception as exc:
        logger.error(
            f"Machine token verification failed: {redact_text(str(exc), max_chars=500)}",
            event="auth.machine_token.verification_failed",
            data={"error": redact_text(str(exc), max_chars=500)},
        )
        raise ApiError(
            503, ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE, "Unable to verify machine token at this time."
        ) from exc

    if not isinstance(claims, dict):
        raise ApiError(401, ErrorCode.MACHINE_PAYLOAD_INVALID, "Invalid machine token payload")
    if not _is_machine_token_payload(claims):
        raise ApiError(403, ErrorCode.MACHINE_TOKEN_REQUIRED, MACHINE_TOKEN_CLASSIFICATION_DETAIL)

    required_scope = (settings.AUTH0_M2M_REQUIRED_SCOPE or "").strip()
    token_scopes = _extract_token_scopes(claims)
    if required_scope and required_scope not in token_scopes:
        raise ApiError(
            403, ErrorCode.MACHINE_SCOPE_REQUIRED, f"Machine token is missing required scope: {required_scope}"
        )
    return claims


async def _verify_user_token(token: str) -> dict:
    try:
        claims = await _verify_token_against_trust_entries(
            token,
            trust_entries=_get_user_trust_entries(),
            principal_label="user",
        )
    except HTTPException:
        raise
    except jwt.ExpiredSignatureError:
        raise ApiError(401, ErrorCode.USER_TOKEN_EXPIRED, "User token has expired") from None
    except jwt.InvalidTokenError as exc:
        raise ApiError(401, ErrorCode.USER_TOKEN_INVALID, "Invalid user token") from exc
    except Exception as exc:
        logger.error(
            f"User token verification failed: {redact_text(str(exc), max_chars=500)}",
            event="auth.user_token.verification_failed",
            data={"error": redact_text(str(exc), max_chars=500)},
        )
        raise ApiError(
            503, ErrorCode.USER_VERIFICATION_UNAVAILABLE, "Unable to verify user token at this time."
        ) from exc

    if not isinstance(claims, dict):
        raise ApiError(401, ErrorCode.USER_PAYLOAD_INVALID, "Invalid user token payload")
    if _is_machine_token_payload(claims):
        raise ApiError(403, ErrorCode.MACHINE_TOKEN_FORBIDDEN, MACHINE_TOKEN_ON_USER_PATH_DETAIL)
    return claims


TokenKind = Literal["auth_service", "runtime", "machine", "user", "admin_provider"]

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


def _custom_admin_auth_enabled() -> bool:
    return not is_builtin_provider(config_settings.AGENTFLOW_ADMIN_AUTH_PROVIDER)


async def _verify_admin_provider(request: Request | None, token: str) -> dict:
    try:
        provider = plugin_registry.get_admin_auth_provider(config_settings.AGENTFLOW_ADMIN_AUTH_PROVIDER)
        principal = await provider.authenticate(token=token, headers=dict(request.headers) if request else None)
    except HTTPException:
        raise
    except jwt.InvalidTokenError as exc:
        raise ApiError(401, ErrorCode.ADMIN_CREDENTIALS_INVALID, "Invalid or expired admin credentials.") from exc
    except Exception as exc:
        logger.warning(
            "Configured admin authentication provider failed", exc_info=True, event="auth.admin_provider.failed"
        )
        raise ApiError(
            503, ErrorCode.ADMIN_PROVIDER_UNAVAILABLE, "Admin authentication provider is unavailable."
        ) from exc
    if principal is None:
        raise ApiError(401, ErrorCode.ADMIN_CREDENTIALS_INVALID, "Invalid admin credentials.")
    if principal.principal_type not in ("user", "admin"):
        raise ApiError(403, ErrorCode.USER_PRINCIPAL_REQUIRED, "A user principal is required.")
    if not principal.tenant_name:
        principal = await _resolve_admin_provider_tenant(request, principal)
    return principal.model_dump()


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
    except (PluginProviderNotFoundError, PluginProviderUnavailableError) as exc:
        raise ApiError(503, ErrorCode.TENANT_MAPPER_UNAVAILABLE, "Tenant mapping provider is unavailable.") from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise auth_rejection(exc, status_code=403, detail="Admin tenant mapping could not be verified.") from exc
    if mapping is None or mapping.provider != provider_id or (scope is not None and mapping.scope != scope):
        raise ApiError(403, ErrorCode.ADMIN_TENANT_DENIED, "Admin tenant mapping is not authorized.")
    try:
        tenant_name = validate_tenant_name(mapping.tenant_name)
    except ValueError as exc:
        raise ApiError(403, ErrorCode.TENANT_MAPPING_INVALID, "Admin tenant mapping is invalid.") from exc
    requested_tenant = _optional_identity_header_value(request, TENANT_HEADER)
    if requested_tenant is not None and requested_tenant != tenant_name:
        raise ApiError(403, ErrorCode.TENANT_MAPPING_MISMATCH, "Requested tenant does not match the verified mapping.")
    return principal.model_copy(update={"tenant_name": tenant_name, "tenant_id": mapping.tenant_id or tenant_name})


async def verify_token_for_request(
    request: Request | None,
    token: str,
    *,
    purpose: Literal["tenant", "user", "principal"] = "tenant",
) -> tuple[TokenKind, dict]:
    """Route credentials once and cache successful verification for this request.

    Native sessions and auth-service tokens always retain their own verifiers.
    Auth0 can issue both user and machine credentials from the same issuer.
    The selected verifier checks the signature, audience and credential class.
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
    elif not legacy_user_only and isinstance(unverified_claims, dict) and _is_machine_token_payload(unverified_claims):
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


def _extract_token_scopes(claims: dict) -> list[str]:
    scopes: list[str] = []
    raw_scope = claims.get("scope")
    if isinstance(raw_scope, str):
        scopes.extend(scope for scope in raw_scope.split() if scope)

    permission_claims = [claims.get("permissions")]
    permission_claims.extend(claims.get(f"{prefix}permissions") for prefix in _claim_prefixes())
    custom_claims = claims.get(AUTH0_CLAIM_KEY)
    if isinstance(custom_claims, dict):
        permission_claims.append(custom_claims.get("permissions"))

    for raw_permissions in permission_claims:
        if isinstance(raw_permissions, list):
            scopes.extend(str(scope).strip() for scope in raw_permissions if str(scope).strip())
    return list(dict.fromkeys(scopes))


def _extract_machine_token_tenant(claims: dict) -> str | None:
    raw_claim_keys = [f"{prefix}tenant" for prefix in _claim_prefixes()]
    raw_claim_keys.append("tenant")
    for claim_key in raw_claim_keys:
        claim_value = claims.get(claim_key)
        if isinstance(claim_value, str) and claim_value.strip():
            return claim_value.strip()

    custom_claims = claims.get(AUTH0_CLAIM_KEY)
    if isinstance(custom_claims, dict):
        tenant_value = custom_claims.get("tenant")
        if isinstance(tenant_value, str) and tenant_value.strip():
            return tenant_value.strip()

    return None


def _extract_user_token_tenant(claims: dict) -> str | None:
    parsed = parse_special_keys(dict(claims))
    claim_data = parsed.get(AUTH0_CLAIM_KEY, {})
    if not isinstance(claim_data, dict):
        return None
    tenant_value = claim_data.get("tenant")
    return tenant_value.strip() if isinstance(tenant_value, str) and tenant_value.strip() else None


def _claim_object(claims: dict) -> dict:
    value = claims.get(AUTH0_CLAIM_KEY)
    if isinstance(value, dict):
        return value
    if AUTH0_LEGACY_CLAIM_KEY is None:
        return {}
    legacy_value = claims.get(AUTH0_LEGACY_CLAIM_KEY)
    return legacy_value if isinstance(legacy_value, dict) else {}


def _extract_namespaced_claim(claims: dict, claim_name: str) -> str | None:
    for prefix in _claim_prefixes():
        claim_value = claims.get(f"{prefix}{claim_name}")
        if isinstance(claim_value, str) and claim_value.strip():
            return claim_value.strip()
    return None


def _extract_delegated_actor_claim(claims: dict, claim_name: str) -> object | None:
    """Return an unmodified signed actor claim so identity validation can fail closed."""
    for prefix in _claim_prefixes():
        claim_key = f"{prefix}{claim_name}"
        if claim_key in claims:
            return claims[claim_key]

    custom_claims = claims.get(AUTH0_CLAIM_KEY)
    if isinstance(custom_claims, dict) and claim_name in custom_claims:
        return custom_claims[claim_name]
    return None


def _extract_auth_service_claim(claims: dict, claim_name: str, *, custom_claim_name: str | None = None) -> str | None:
    claim_value = claims.get(claim_name)
    if isinstance(claim_value, str) and claim_value.strip():
        return claim_value.strip()

    custom_value = _claim_object(claims).get(custom_claim_name or claim_name)
    if isinstance(custom_value, str) and custom_value.strip():
        return custom_value.strip()

    return _extract_namespaced_claim(claims, custom_claim_name or claim_name)


class _AccountContextClaims(TypedDict):
    account_id: str | None
    authorized_account_id: str | None
    parent_account_id: str | None
    root_account_id: str | None
    account_type: str | None
    role: str | None
    deployment_env: str | None


def _extract_account_context_claims(claims: dict) -> _AccountContextClaims:
    """Normalize signed account context across accepted user-token formats."""

    return {
        "account_id": _extract_auth_service_claim(claims, "account_id", custom_claim_name="tenant_id"),
        "authorized_account_id": _extract_auth_service_claim(claims, "authorized_account_id"),
        "parent_account_id": _extract_auth_service_claim(claims, "parent_account_id"),
        "root_account_id": _extract_auth_service_claim(claims, "root_account_id"),
        "account_type": _extract_auth_service_claim(claims, "account_type"),
        "role": _extract_auth_service_claim(claims, "role"),
        "deployment_env": _extract_auth_service_claim(claims, "deployment_env"),
    }


def _auth_service_token_use(claims: dict) -> str:
    return str(claims.get("token_use") or "").strip().lower()


def _auth_service_principal_type(claims: dict) -> Literal["user", "machine"]:
    token_use = _auth_service_token_use(claims)
    actor_type = str(claims.get("actor_type") or "").strip().lower()
    declared_type = str(claims.get("principal_type") or "").strip().lower()
    if token_use == "client_credentials":
        if actor_type not in {"", "client", "service"} or declared_type not in {"", "machine", "service"}:
            raise ApiError(
                401,
                ErrorCode.AUTH_SERVICE_CLAIMS_CONFLICT,
                "Auth-service token has contradictory machine principal claims.",
            )
        return "machine"
    if token_use == AUTH_SERVICE_USER_EXCHANGE_TOKEN_USE:
        if actor_type not in {"", "user", "human"} or declared_type not in {"", "user", "human"}:
            raise ApiError(
                401,
                ErrorCode.AUTH_SERVICE_CLAIMS_CONFLICT,
                "Auth-service token has contradictory user principal claims.",
            )
        return "user"
    raise ApiError(401, ErrorCode.TOKEN_USE_UNSUPPORTED, "Auth-service token has unsupported token_use.")


def _verified_issuer(claims: dict, *, fallback: str | None = None, detail: str) -> str:
    issuer = claims.get("iss") or fallback
    if not isinstance(issuer, str) or not issuer.strip():
        raise ApiError(401, ErrorCode.TOKEN_ISSUER_INVALID, detail)
    return _issuer_cache_key(issuer)


def _principal_ref(*, claims: dict, provider: str, subject: str, kind: Literal["human", "service"]) -> PrincipalRef:
    fallback_issuer = None
    if provider == "auth0":
        fallback_issuer = settings.AUTH0_ISSUER or (
            f"https://{settings.AUTH0_DOMAIN.strip().rstrip('/')}" if settings.AUTH0_DOMAIN else None
        )
    elif provider == "agentflow-auth":
        fallback_issuer = settings.AUTH_SERVICE_ISSUER
    return PrincipalRef(
        provider=provider,
        issuer=_verified_issuer(claims, fallback=fallback_issuer, detail="Verified token is missing issuer."),
        subject=subject,
        kind=kind,
    )


def _require_authenticated_principal_id(value: object, *, invalid_detail: str) -> str:
    """Validate an auth-boundary principal ID without repairing it."""
    if not is_exact_str(value):
        raise ApiError(401, ErrorCode.PRINCIPAL_ID_INVALID, invalid_detail)
    return value


def _bind_authenticated_principal(principal: AuthenticatedPrincipal) -> AuthenticatedPrincipal:
    """Bind the one principal object after all verified claims are validated."""
    set_auth_principal(principal)
    return principal


async def _bind_principal_with_budget_identity(
    principal: AuthenticatedPrincipal,
) -> AuthenticatedPrincipal:
    """Bind a principal after resolving the guardrail identity of its budget context.

    Credentials outside the runtime-session flow are seeded with a bare
    tenant-primary budget context. That context still advertises which guardrail
    kinds apply, so a tenant whose policy enables a per-user cap fails closed
    against it: the guardrail cannot be resolved from identity and every provider
    attempt is refused. The identity is bound here, once, from the principal the
    request already authenticated - not deeper down, where enforcement no longer
    has a credential to derive it from.

    Runtime-session credentials are excluded: their context is rehydrated from
    the signed snapshot with its identity already resolved, and re-deriving it
    per request would let a later identity change outrank the sealed one.
    """
    if principal.runtime_budget_context is None:  # every caller seeds one; attaching to None raised AttributeError
        raise RuntimeError("An authenticated principal must carry a budget context before its identity binds")
    budget_context = await attach_budget_guardrail_identity(
        principal=to_plugin_auth_principal(principal),
        context=principal.runtime_budget_context,
    )
    return _bind_authenticated_principal(principal.model_copy(update={"runtime_budget_context": budget_context}))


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


async def _get_machine_principal(request: Request, token: str, claims: dict | None = None) -> AuthenticatedPrincipal:
    claims = claims or await _verify_machine_token(token)

    user_id = _require_authenticated_principal_id(
        claims.get("sub"),
        invalid_detail="Invalid machine token: missing authenticated service subject.",
    )
    declared_user_header = read_identity_header(request, USER_ID_HEADER)
    if declared_user_header is not None:
        declared_user_id = _require_unpadded_identity_header(declared_user_header)
        # The user-id header attests the verified service identity; it never selects an on-behalf-of user.
        if declared_user_id != user_id:
            raise ApiError(
                403,
                ErrorCode.MACHINE_SUBJECT_MISMATCH,
                f"{declared_user_header.sent_as} header must match the authenticated machine subject.",
            )
    token_tenant = _extract_machine_token_tenant(claims)
    if not token_tenant:
        raise ApiError(403, ErrorCode.TOKEN_TENANT_MISSING, "Machine token is missing required tenant claim.")
    tenant_header = read_identity_header(request, TENANT_HEADER)
    if tenant_header is not None and token_tenant != _require_unpadded_identity_header(tenant_header):
        raise ApiError(
            403,
            ErrorCode.MACHINE_TENANT_MISMATCH,
            f"Machine token tenant claim does not match {tenant_header.sent_as} header.",
        )
    credential_identity = _principal_ref(claims=claims, provider="auth0", subject=user_id, kind="service")
    actor_claims = {
        "actor_user_id": _extract_delegated_actor_claim(claims, "actor_user_id"),
        "actor_issuer": _extract_delegated_actor_claim(claims, "actor_issuer"),
        "actor_provider": _extract_delegated_actor_claim(claims, "actor_provider"),
    }
    delegated_actor: DelegatedActor | None = None
    if any(value is not None for value in actor_claims.values()):
        if not all(value is not None for value in actor_claims.values()):
            raise ApiError(
                403, ErrorCode.DELEGATION_CLAIMS_INCOMPLETE, "Machine token includes incomplete delegated actor claims."
            )
        required_delegation_scope = settings.AUTH0_M2M_DELEGATION_REQUIRED_SCOPE.strip()
        if not required_delegation_scope:
            raise ApiError(503, ErrorCode.DELEGATION_UNCONFIGURED, "Machine-token delegation is not configured.")
        token_scopes = _extract_token_scopes(claims)
        if required_delegation_scope not in token_scopes:
            raise ApiError(
                403,
                ErrorCode.DELEGATION_SCOPE_REQUIRED,
                f"Machine token is missing required delegation scope: {required_delegation_scope}",
            )
        actor_subject = _require_authenticated_principal_id(
            actor_claims["actor_user_id"],
            invalid_detail="Invalid machine token: actor_user_id must be a non-empty string without padding.",
        )
        actor_issuer = _require_authenticated_principal_id(
            actor_claims["actor_issuer"],
            invalid_detail="Invalid machine token: delegated actors require signed actor_issuer.",
        )
        actor_provider = _require_authenticated_principal_id(
            actor_claims["actor_provider"],
            invalid_detail="Invalid machine token: delegated actors require signed actor_provider.",
        )
        effective_identity = PrincipalRef(
            provider=actor_provider,
            issuer=actor_issuer,
            subject=actor_subject,
            kind="human",
        )
        delegated_actor = DelegatedActor(identity=effective_identity)
    else:
        effective_identity = credential_identity
    tenant_name = _apply_tenant_context(
        token_tenant,
        invalid_detail="Machine token includes an invalid tenant claim.",
    )

    client_id = str(claims.get("azp") or claims.get("client_id") or "").strip() or None
    display_name = client_id or user_id

    await _apply_tenant_service_tier_context()

    return await _bind_principal_with_budget_identity(
        AuthenticatedPrincipal(
            identity=effective_identity,
            credential_identity=credential_identity,
            delegated_actor=delegated_actor,
            email=None,
            tenant_name=tenant_name,
            name=display_name,
            auth0_client_id=client_id,
            token_scopes=tuple(_extract_token_scopes(claims)),
            token_use=parse_token_use(str(claims.get("token_use") or claims.get("gty") or "").strip()),
            runtime_budget_context=tenant_budget_context(tenant_name),
            token_claims=dict(claims),
        )
    )


async def _build_auth_service_principal(
    claims: dict,
    *,
    allow_machine: bool,
) -> AuthenticatedPrincipal:
    subject = _require_authenticated_principal_id(
        claims.get("sub"),
        invalid_detail="Invalid auth-service token: missing subject",
    )

    principal_type = _auth_service_principal_type(claims)
    if principal_type == "machine" and not allow_machine:
        raise ApiError(403, ErrorCode.MACHINE_TOKEN_FORBIDDEN, MACHINE_TOKEN_ON_USER_PATH_DETAIL)

    tenant_name = _extract_auth_service_claim(claims, "tenant")
    if not tenant_name:
        raise ApiError(403, ErrorCode.TOKEN_TENANT_MISSING, "Auth-service token is missing required tenant claim.")

    actor_user_id = claims.get("actor_user_id")
    credential_identity = _principal_ref(
        claims=claims,
        provider="agentflow-auth",
        subject=subject,
        kind="service" if principal_type == "machine" or actor_user_id is not None else "human",
    )
    delegated_actor: DelegatedActor | None = None
    if actor_user_id is not None:
        if principal_type != "user":
            raise ApiError(
                403, ErrorCode.MACHINE_ACTOR_FORBIDDEN, "Auth-service machine tokens must not include actor_user_id."
            )
        actor_subject = _require_authenticated_principal_id(
            actor_user_id,
            invalid_detail="Invalid auth-service token: actor_user_id must be a non-empty string without padding.",
        )
        actor_issuer = _require_authenticated_principal_id(
            claims.get("actor_issuer"),
            invalid_detail="Invalid auth-service token: delegated actors require signed actor_issuer.",
        )
        actor_provider = _require_authenticated_principal_id(
            claims.get("actor_provider"),
            invalid_detail="Invalid auth-service token: delegated actors require signed actor_provider.",
        )
        effective_identity = PrincipalRef(
            provider=actor_provider,
            issuer=actor_issuer,
            subject=actor_subject,
            kind="human",
        )
        delegated_actor = DelegatedActor(identity=effective_identity)
    else:
        effective_identity = credential_identity
    tenant_name = _apply_tenant_context(
        tenant_name,
        invalid_detail="Auth-service token includes an invalid tenant claim.",
    )

    client_id = str(claims.get("azp") or claims.get("client_id") or "").strip() or None
    if principal_type == "user":
        name = extract_standard_profile_name(claims)
    else:
        name = str(claims.get("name") or "").strip() or (client_id if principal_type == "machine" else None) or None
    email = str(claims.get("email") or "").strip() or None
    token_use = parse_token_use(_auth_service_token_use(claims))

    await _apply_tenant_service_tier_context()

    return await _bind_principal_with_budget_identity(
        AuthenticatedPrincipal(
            identity=effective_identity,
            credential_identity=credential_identity,
            delegated_actor=delegated_actor,
            email=email,
            tenant_name=tenant_name,
            name=name,
            auth0_client_id=client_id,
            token_scopes=tuple(_extract_token_scopes(claims)),
            token_use=token_use,
            **_extract_account_context_claims(claims),
            runtime_budget_context=tenant_budget_context(tenant_name),
            token_claims=dict(claims),
        )
    )


async def load_runtime_snapshot(
    *,
    snapshot_id: uuid.UUID,
    principal_key: str,
    session_family: uuid.UUID,
    generation: int,
    context_digest: str,
    tenant_name: str,
    principal_id: str,
    principal_type: str,
    expected_provider: str,
):
    """Load a server-owned runtime snapshot from the selected tenant shard."""

    database = await get_database()
    async with database.async_session_factory() as session:
        return await load_runtime_snapshot_in_session(
            session,
            snapshot_id=snapshot_id,
            principal_key=principal_key,
            session_family=session_family,
            generation=generation,
            context_digest=context_digest,
            tenant_name=tenant_name,
            principal_id=principal_id,
            principal_type=principal_type,
            expected_provider=expected_provider,
        )


async def _validate_runtime_snapshot_scope(
    *,
    runtime_principal: dict[str, Any],
    runtime_provider: str,
    scope_path: list[Any],
) -> None:
    """Revalidate persisted hierarchy authority on every runtime request."""

    # Tenant-level sessions have an explicit empty hierarchy ceiling. There is
    # no selected provider path to validate and no scoped access to widen.
    if not scope_path:
        return

    def required_scope_value(segment: dict[str, Any], key: str) -> str:
        value = segment.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"scope segment {key} is missing or invalid")
        return value

    try:
        refs = tuple(
            ScopeRef(
                provider=required_scope_value(segment, "provider"),
                scope_type=required_scope_value(segment, "scopeType"),
                scope_id=required_scope_value(segment, "scopeId"),
            )
            for segment in scope_path
            if isinstance(segment, dict)
        )
        if len(refs) != len(scope_path) or any(ref.provider != runtime_provider for ref in refs):
            raise ValueError("scope path is incomplete or belongs to another provider")

        configured_provider = str(config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER or "").strip()
        if configured_provider != runtime_provider:
            raise ValueError("runtime scope provider is no longer configured for scope resolution")

        raw_metadata = runtime_principal.get("metadata")
        metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
        raw_scopes = runtime_principal.get("scopes")
        if not isinstance(raw_scopes, list) or not all(isinstance(scope, str) for scope in raw_scopes):
            raise ValueError("principal scopes are invalid")
        principal = PluginAuthPrincipal.model_validate(
            {
                "provider": runtime_principal.get("provider"),
                "issuer": runtime_principal.get("issuer"),
                "subject": runtime_principal.get("subject"),
                "principal_type": runtime_principal.get("principalType"),
                "tenant_name": runtime_principal.get("tenantName"),
                "tenant_id": runtime_principal.get("tenantId"),
                "user_id": runtime_principal.get("userId"),
                "email": runtime_principal.get("email"),
                "display_name": runtime_principal.get("displayName"),
                "scopes": tuple(raw_scopes),
                "metadata": metadata,
                "public_metadata_keys": tuple(metadata),
                "runtime_metadata_keys": tuple(metadata),
            }
        )
        resolver = plugin_registry.get_scope_resolver(runtime_provider)
        if not isinstance(resolver, ValidatedScopePathResolver):
            raise PluginProviderUnavailableError("Runtime request admission requires a validated scope-path resolver.")
        validated = await resolver.resolve_validated_scope_path(principal=principal, path=refs)
        if tuple(segment.ref for segment in validated.segments) != refs:
            raise ValueError("scope hierarchy changed")
    except ValueError as exc:
        raise ApiError(
            401, ErrorCode.RUNTIME_SCOPE_INVALID, "Runtime session scope authority is stale or invalid."
        ) from exc
    except (PluginProviderNotFoundError, PluginProviderUnavailableError) as exc:
        logger.error(
            f"Runtime scope authority provider is unavailable: {redact_text(str(exc))}",
            exc_info=True,
            event="auth.runtime_scope.provider_unavailable",
            data={"error": redact_text(str(exc))},
        )
        raise ApiError(
            503, ErrorCode.RUNTIME_SCOPE_UNAVAILABLE, "Runtime session scope verification is temporarily unavailable."
        ) from exc
    except Exception as exc:  # noqa: BLE001 - dependency outages are retryable, never authorization fallbacks
        logger.error(
            f"Runtime scope authority verification failed: {redact_text(str(exc))}",
            exc_info=True,
            event="auth.runtime_scope.verification_failed",
            data={"error": redact_text(str(exc))},
        )
        raise ApiError(
            503, ErrorCode.RUNTIME_SCOPE_UNAVAILABLE, "Runtime session scope verification is temporarily unavailable."
        ) from exc


async def _build_runtime_session_principal(claims: dict) -> AuthenticatedPrincipal:
    _require_authenticated_principal_id(
        claims.get("sub"),
        invalid_detail="Invalid runtime session token: missing subject",
    )

    tenant_name = str(claims.get("tenant") or "").strip()
    if not tenant_name:
        raise ApiError(403, ErrorCode.RUNTIME_TENANT_MISSING, "Runtime session token is missing required tenant claim.")

    principal_type, identity = _runtime_session_identity(claims)
    tenant_name = _apply_tenant_context(
        tenant_name,
        invalid_detail="Runtime session token includes an invalid tenant claim.",
    )

    runtime_provider_claim = str(claims.get("principal_provider") or "").strip()
    if not runtime_provider_claim:
        raise ApiError(
            401, ErrorCode.RUNTIME_PROVIDER_CLAIM_MISSING, "Runtime session token is missing its principal provider."
        )
    try:
        snapshot_id = uuid.UUID(str(claims.get("snapshot_id")))
        session_family = uuid.UUID(str(claims.get("session_family")))
        generation = int(claims.get("generation") or 0)  # an absent generation fails the check below
        context_digest = str(claims.get("context_digest") or "")
        if generation < 1 or len(context_digest) != 64:
            raise ValueError("invalid generation or digest")
        principal_key = runtime_principal_key(
            provider=identity.provider,
            issuer=identity.issuer,
            subject=identity.subject,
        )
        snapshot = await load_runtime_snapshot(
            snapshot_id=snapshot_id,
            principal_key=principal_key,
            session_family=session_family,
            generation=generation,
            context_digest=context_digest,
            tenant_name=tenant_name,
            principal_id=identity.user_id,
            principal_type=principal_type,
            expected_provider=runtime_provider_claim,
        )
    except (TypeError, ValueError, RuntimeSessionReplayError) as exc:
        raise ApiError(401, ErrorCode.RUNTIME_SESSION_INVALID, "Runtime session is stale or invalid.") from exc
    except Exception as exc:  # noqa: BLE001 - storage outage is not an invalid credential
        logger.error(
            f"Runtime policy snapshot lookup failed: {redact_text(str(exc), max_chars=500)}",
            exc_info=True,
            event="auth.runtime_policy.lookup_failed",
            data={"error": redact_text(str(exc), max_chars=500)},
        )
        raise ApiError(
            503, ErrorCode.RUNTIME_VERIFICATION_UNAVAILABLE, "Runtime session verification is temporarily unavailable."
        ) from exc

    snapshot_document = snapshot.context_document
    runtime_context = snapshot_document.get("runtime")
    if not isinstance(runtime_context, dict):
        raise ApiError(401, ErrorCode.RUNTIME_SESSION_INVALID, "Runtime session is stale or invalid.")
    runtime_principal = runtime_context.get("principal")
    runtime_principal = runtime_principal if isinstance(runtime_principal, dict) else {}

    client_id = snapshot_document.get("clientId", claims.get("client_id"))
    if client_id is not None and (not isinstance(client_id, str) or not client_id or client_id != client_id.strip()):
        raise ApiError(401, ErrorCode.RUNTIME_CLIENT_INVALID, "Runtime session contains an invalid client identity.")

    email = str(snapshot_document.get("email") or runtime_principal.get("email") or "").strip() or None
    # A missing name stays missing: never silently fall back to the email.
    name = str(snapshot_document.get("name") or runtime_principal.get("displayName") or "").strip() or None
    runtime_provider = str(runtime_context.get("provider") or runtime_provider_claim or "").strip() or None
    scope_path = runtime_context.get("scopePath")
    if not isinstance(scope_path, list):
        raise ApiError(401, ErrorCode.RUNTIME_SCOPE_INVALID, "Runtime session scope authority is stale or invalid.")
    # Empty authority is valid only for an explicitly issued tenant-level user
    # session. A scoped snapshot must never degrade to the unscoped baseline.
    fallback = runtime_context.get("fallback")
    if not scope_path and (
        principal_type == "machine" or not isinstance(fallback, dict) or fallback.get("tenantLevel") is not True
    ):
        raise ApiError(401, ErrorCode.RUNTIME_SCOPE_INVALID, "Runtime session scope authority is stale or invalid.")
    if scope_path:
        detail = runtime_context.get("effectiveConfigDetail")
        if not isinstance(detail, dict) or not isinstance(detail.get("resourceDecisions"), list):
            raise ApiError(
                401, ErrorCode.RUNTIME_SCOPE_POLICY_INVALID, "Runtime session scope policy is missing or invalid."
            )
    await _validate_runtime_snapshot_scope(
        runtime_principal=runtime_principal,
        runtime_provider=runtime_provider or "",
        scope_path=scope_path,
    )
    # The token is opaque, so rehydrate the scope values downstream code reads
    # from token_claims (storage partitioning, prompt catalog identity). They
    # come from the persisted row, which is session-atomic and tamper-proof.
    claims = {
        **claims,
        "provider": runtime_provider,
        "scope_partition": snapshot.canonical_partition_key,
        "scope_partition_enforced": bool(runtime_context.get("scopePartitionEnforced")),
        "scope_path": scope_path,
        "policy_snapshot_id": str(snapshot.snapshot_id),
        "policy_snapshot_revision": str(snapshot.policy_revision),
        "policy_snapshot_digest": snapshot.policy_digest,
    }
    budget_context, effective_config = _runtime_session_policy(runtime_context)

    await _apply_tenant_service_tier_context()

    principal = AuthenticatedPrincipal(
        identity=identity,
        credential_identity=identity,
        email=email,
        tenant_name=tenant_name,
        name=name,
        auth0_client_id=client_id,
        token_scopes=tuple(_extract_token_scopes(claims)),
        token_use=RUNTIME_SESSION_TOKEN_USE,  # the runtime verifier admits only runtime_session tokens
        account_id=str(claims.get("account_id") or runtime_context.get("accountId") or "").strip() or None,
        authorized_account_id=str(claims.get("authorized_account_id") or "").strip() or None,
        parent_account_id=str(claims.get("parent_account_id") or "").strip() or None,
        root_account_id=str(claims.get("root_account_id") or "").strip() or None,
        account_type=str(claims.get("account_type") or "").strip() or None,
        role=str(claims.get("role") or "").strip() or None,
        deployment_env=str(claims.get("deployment_env") or runtime_context.get("provider") or "").strip() or None,
        runtime_provider=runtime_provider,
        runtime_scope_path=tuple(scope_path),
        runtime_effective_config=dict(effective_config),
        runtime_budget_context=budget_context,
        runtime_context=dict(runtime_context),
        token_claims=dict(claims),
    )
    try:
        runtime_resource_decisions(principal)
    except ValueError as exc:
        raise ApiError(
            401, ErrorCode.RUNTIME_SCOPE_POLICY_INVALID, "Runtime session scope policy is missing or invalid."
        ) from exc
    return _bind_authenticated_principal(principal)


def _runtime_session_identity(claims: dict) -> tuple[Literal["user", "machine"], PrincipalRef]:
    session_principal_type = str(claims.get("principal_type") or "").strip().lower()
    if session_principal_type in {"machine", "service"}:
        principal_type: Literal["user", "machine"] = "machine"
    elif session_principal_type in {"user", "human"}:
        principal_type = "user"
    else:
        raise ApiError(
            401, ErrorCode.RUNTIME_PRINCIPAL_UNSUPPORTED, "Runtime session token has unsupported principal_type."
        )

    principal_provider = _require_authenticated_principal_id(
        claims.get("principal_provider"),
        invalid_detail="Invalid runtime session token: missing principal_provider.",
    )
    principal_issuer = _require_authenticated_principal_id(
        claims.get("principal_issuer"),
        invalid_detail="Invalid runtime session token: missing principal_issuer.",
    )
    principal_subject = _require_authenticated_principal_id(
        claims.get("principal_subject"),
        invalid_detail="Invalid runtime session token: missing principal_subject.",
    )
    identity = PrincipalRef(
        provider=principal_provider,
        issuer=principal_issuer,
        subject=principal_subject,
        kind="service" if principal_type == "machine" else "human",
    )
    declared_user_id = _require_authenticated_principal_id(
        claims.get("user_id"),
        invalid_detail="Invalid runtime session token: user_id must be a non-empty string without padding.",
    )
    if declared_user_id != identity.user_id:
        raise ApiError(
            401,
            ErrorCode.RUNTIME_SUBJECT_MISMATCH,
            "Runtime session token user_id does not match its signed principal identity.",
        )
    return principal_type, identity


def _runtime_session_policy(runtime_context: dict[str, Any]) -> tuple[BudgetContext, dict[str, Any]]:
    raw_budget_context = runtime_context.get("budgetContext")
    if not isinstance(raw_budget_context, dict):
        raise ApiError(
            401, ErrorCode.RUNTIME_POLICY_BUDGET_MISSING, "Runtime policy snapshot is missing its budget context."
        )
    try:
        budget_context = BudgetContext.model_validate(raw_budget_context)
    except ValueError as exc:
        raise ApiError(
            401, ErrorCode.RUNTIME_POLICY_BUDGET_INVALID, "Runtime policy snapshot contains an invalid budget context."
        ) from exc
    effective_config = runtime_context.get("effectiveConfig", {})
    if not isinstance(effective_config, dict):
        raise ApiError(
            401,
            ErrorCode.RUNTIME_CONFIG_INVALID,
            "Invalid runtime session token: effectiveConfig violates the settings contract.",
        )
    try:
        effective_config = validate_runtime_effective_config(effective_config)
    except ValueError as exc:
        raise ApiError(
            401,
            ErrorCode.RUNTIME_CONFIG_INVALID,
            "Invalid runtime session token: effectiveConfig violates the settings contract.",
        ) from exc
    return budget_context, effective_config


def _optional_header_value(request: Request | None, header_name: str) -> str | None:
    if request is None:
        return None
    value = request.headers.get(header_name)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def selected_scope_from_headers(request: Request) -> Any | None:
    try:
        return selected_scope_ref_from_headers(request)
    except IncompleteSelectedScopeHeaders as exc:
        raise ApiError(
            403, ErrorCode.SCOPE_HEADERS_INCOMPLETE, "Tenant-scoped requests require complete selected scope headers."
        ) from exc
    except InvalidSelectedScopeHeaders as exc:
        raise ApiError(403, ErrorCode.SCOPE_HEADERS_INVALID, "Selected scope headers are invalid.") from exc


_selected_scope_from_headers = selected_scope_from_headers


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

    if selected_scope.provider != config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER:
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
    return config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER.strip() or DEFAULT_PROVIDER_ID


def _tenant_override_mapping_enabled(provider_id: str) -> bool:
    return not is_builtin_provider(provider_id)


async def _resolve_verified_user_tenant_override(
    *,
    request: Request | None,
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
        provider="auth0",
        issuer=_verified_issuer(
            claims,
            fallback=settings.AUTH0_ISSUER or settings.AUTH0_DOMAIN,
            detail="Verified token is missing issuer.",
        ),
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


async def build_user_principal(
    claims: dict,
    *,
    raw_token: str,
    request: Request | None = None,
    verified_principal: AuthPrincipal | None = None,
) -> AuthenticatedPrincipal:
    user_info = dict(claims) if verified_principal else parse_special_keys(dict(claims))

    subject = _require_authenticated_principal_id(
        verified_principal.subject if verified_principal else user_info.get("sub"),
        invalid_detail="Invalid token: missing user ID",
    )
    identity = _principal_ref(
        claims=claims,
        provider=verified_principal.provider if verified_principal else "auth0",
        subject=subject,
        kind="human",
    )

    email = verified_principal.email if verified_principal else user_info.get("email")
    email = email.strip() if isinstance(email, str) and email.strip() else None
    # These are the standard OIDC/Auth0 profile claim names. Provider-specific
    # application fields belong in an extension request-profile provider.
    name = verified_principal.display_name if verified_principal else extract_standard_profile_name(user_info)

    # Extract tenant from custom claims (matches core API)
    claim_data = user_info.get(AUTH0_CLAIM_KEY, {})
    tenant_name = claim_data.get("tenant") if isinstance(claim_data, dict) else None
    if verified_principal:
        tenant_name = verified_principal.tenant_name
    if not tenant_name:
        raise ApiError(
            403,
            ErrorCode.TENANT_MAPPING_MISSING,
            "User account is not associated with a tenant. Contact your administrator.",
        )
    try:
        base_tenant_name = validate_tenant_name(str(tenant_name).strip())
    except ValueError as exc:
        logger.warning(
            f"Rejecting invalid tenant claim for subject {subject}",
            event="auth.tenant_claim.invalid",
            data={"subject": subject},
        )
        raise ApiError(
            403,
            ErrorCode.TENANT_MAPPING_INVALID,
            "User account has an invalid tenant mapping. Contact your administrator.",
        ) from exc
    tenant_name = await _resolve_verified_user_tenant_override(
        request=request,
        subject=subject,
        base_tenant_name=base_tenant_name,
        email=email,
        name=name,
        claims=user_info,
        raw_token=raw_token,
        verified_principal=verified_principal,
    )
    try:
        tenant_name = _apply_tenant_context(
            tenant_name,
            invalid_detail="User account has an invalid tenant mapping. Contact your administrator.",
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            logger.warning(
                f"Rejecting invalid tenant claim for subject {subject}",
                event="auth.tenant_claim.invalid",
                data={"subject": subject},
            )
        raise

    await _apply_tenant_service_tier_context()

    return await _bind_principal_with_budget_identity(
        AuthenticatedPrincipal(
            identity=identity,
            credential_identity=identity,
            email=email,
            tenant_name=tenant_name,
            name=name,
            token_scopes=verified_principal.scopes if verified_principal else tuple(_extract_token_scopes(user_info)),
            **_extract_account_context_claims(user_info),
            token_claims=dict(claims),
            runtime_budget_context=tenant_budget_context(tenant_name),
        )
    )


def parse_special_keys(payload: dict) -> dict:
    """
    Parse Auth0 custom claims with the configured namespace prefix.

    Converts namespaced claims to dot-notation under the AUTH0_CLAIM_KEY.
    Matches core API pattern.
    """
    existing_claims = payload.get(AUTH0_CLAIM_KEY, {})
    if not isinstance(existing_claims, dict):
        raise ApiError(401, ErrorCode.USER_CLAIM_INVALID, f"Invalid token: {AUTH0_CLAIM_KEY} claim is not an object.")
    parsed_claims = dict(existing_claims)
    if AUTH0_LEGACY_CLAIM_KEY is not None and AUTH0_LEGACY_CLAIM_KEY != AUTH0_CLAIM_KEY:
        legacy_claims = payload.get(AUTH0_LEGACY_CLAIM_KEY)
        if isinstance(legacy_claims, dict):
            for key, value in legacy_claims.items():
                parsed_claims.setdefault(key, value)
    payload[AUTH0_CLAIM_KEY] = parsed_claims

    prefixes = _claim_prefixes()
    for key in list(payload.keys()):
        for prefix in prefixes:
            if key.startswith(prefix):
                parsed_key = key.removeprefix(prefix).lstrip("/")
                if parsed_key:
                    if prefix in AUTH0_LEGACY_CLAIM_NAMESPACES and prefix not in (
                        AUTH0_KEY_PREFIX,
                        AUTH0_CLAIM_NAMESPACE.strip(),
                    ):
                        payload[AUTH0_CLAIM_KEY].setdefault(parsed_key, payload[key])
                    else:
                        payload[AUTH0_CLAIM_KEY][parsed_key] = payload[key]
                    del payload[key]
                break

    return payload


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
    if kind == "machine":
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

    return await build_user_principal(claims, raw_token=token, request=request)


def _tenant_from_verified_claims(kind: TokenKind, claims: dict) -> str | None:
    if kind == "admin_provider":
        return AuthPrincipal.model_validate(claims).tenant_name
    if kind == "auth_service":
        return _extract_auth_service_claim(claims, "tenant")
    if kind == "runtime":
        tenant = claims.get("tenant")
        return tenant.strip() if isinstance(tenant, str) and tenant.strip() else None
    if kind == "machine":
        return _extract_machine_token_tenant(claims)
    return _extract_user_token_tenant(claims)


def cached_rate_limit_subject(request: Request, token: str) -> str | None:
    """Read the signed credential identity after the pre-auth tenant check."""
    cached = _cached_verified_token(request, token)
    if cached is None:
        return None
    kind, claims = cached
    if kind == "runtime":
        # The JWT sub identifies the session. Its signed user_id survives renewal.
        subject = claims.get("user_id")
        return subject if isinstance(subject, str) and subject else None
    if kind == "admin_provider":
        identity = AuthPrincipal.model_validate(claims)
        return PrincipalRef(
            provider=identity.provider, issuer=identity.issuer, subject=identity.subject, kind="human"
        ).user_id
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject or subject != subject.strip():
        return None
    try:
        service = kind == "machine" or (kind == "auth_service" and _auth_service_principal_type(claims) == "machine")
        return _principal_ref(
            claims=claims,
            provider="agentflow-auth" if kind == "auth_service" else "auth0",
            subject=subject,
            kind="service" if service else "human",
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
    failures and missing tenant claims return None so callers fall back to a
    non-spoofable identity instead of trusting attacker-controlled input. It
    performs no tenant-context binding and raises nothing.
    """
    if not isinstance(token, str) or not token.strip():
        return None

    try:
        kind, verified = await verify_token_for_request(request, token)
    except HTTPException:
        return None
    return _tenant_from_verified_claims(kind, verified)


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
