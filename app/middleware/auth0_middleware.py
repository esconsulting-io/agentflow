"""
Auth0 JWT authentication middleware for FastAPI.

This middleware verifies Auth0 JWTs and resolves request principals without
sharing Syncly Core API's user cache. User and machine principals are fully
resolved from verified JWT claims; machine principals also require explicit
tenant/user headers.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import threading
from typing import Literal

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from pydantic import BaseModel, Field

from config.settings import AUTH0_CLAIM_KEY, AUTH0_CLAIM_NAMESPACE, settings
from framework.context.tool_context import set_tenant_context
from framework.database.connection import set_current_tenant, validate_tenant_name
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import (
    PrincipalType,
    request_principal_type,
    request_user_id,
)
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()

_jwks_clients: dict[str, jwt.PyJWKClient] = {}
_jwks_clients_lock = threading.Lock()
MACHINE_TOKEN_CLASSIFICATION_DETAIL = "Bearer token is not a client-credentials machine token."
MACHINE_TOKEN_ON_USER_PATH_DETAIL = "Bearer token is a client-credentials machine token."


class Auth0User(BaseModel):
    """
    Auth0 user information extracted from token.

    Fields:
    - auth0_user_id: Auth0 user ID (e.g., "auth0|...")
    - tenant_name: Tenant name from Auth0 app_metadata (= database name)
    - email: User's email address, when present in the token (optional)
    - name: User's display name, when present in the token (optional)
    - raw_token: The raw verified user JWT, forwarded to the Syncly Core API
      when looking up the principal's ``permissionType``. ``None`` for
      machine principals and dev-bypass users (they take other code paths).
    """

    auth0_user_id: str  # Auth0 user ID (e.g., "auth0|...")
    email: str | None = None
    tenant_name: str  # Tenant name from Auth0 app_metadata (= database name)
    name: str | None = None
    principal_type: Literal["user", "machine"] = "user"
    auth0_client_id: str | None = None
    token_subject: str | None = None
    token_scopes: list[str] = Field(default_factory=list)
    raw_token: str | None = None


security = HTTPBearer(auto_error=False)
SNC_TENANT_HEADER = "snc-tenant"
SNC_USERID_HEADER = "snc-userid"


@dataclass(frozen=True)
class Auth0TrustEntry:
    issuer: str
    audiences: tuple[str, ...]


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
    for prefix in (AUTH0_KEY_PREFIX, AUTH0_CLAIM_NAMESPACE.strip()):
        if prefix and prefix not in prefixes:
            prefixes.append(prefix)
    return tuple(sorted(prefixes, key=len, reverse=True))


def _normalize_non_empty_header(value: str | None, *, header_name: str) -> str:
    """Normalize required header values and reject blank content."""
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Missing required header: {header_name}",
        )
    return value.strip()


def _issuer_cache_key(issuer: str) -> str:
    return issuer.strip().rstrip("/")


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
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"{setting_name} must use issuer|audience[;audience] entries.",
            )
        entries.append(Auth0TrustEntry(issuer=issuer, audiences=audiences))
    return entries


def _legacy_trust_entry(issuer: str | None, audience: str | None) -> list[Auth0TrustEntry]:
    if not issuer or not audience:
        return []
    return [Auth0TrustEntry(issuer=issuer, audiences=(audience,))]


def _get_m2m_trust_entries() -> list[Auth0TrustEntry]:
    entries = _parse_trusted_issuer_audiences(
        settings.AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES,
        setting_name="AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES",
    )
    if entries:
        return entries
    return _legacy_trust_entry(_get_required_m2m_issuer(), _get_required_m2m_audience())


def _get_user_trust_entries() -> list[Auth0TrustEntry]:
    entries = _parse_trusted_issuer_audiences(
        settings.AUTH0_USER_TRUSTED_ISSUER_AUDIENCES,
        setting_name="AUTH0_USER_TRUSTED_ISSUER_AUDIENCES",
    )
    if entries:
        return entries
    return _legacy_trust_entry(_get_required_user_issuer(), _get_required_user_audience())


def _get_required_m2m_issuer() -> str:
    issuer = settings.AUTH0_M2M_ISSUER or settings.AUTH0_ISSUER
    if not issuer and settings.AUTH0_DOMAIN:
        issuer = f"https://{settings.AUTH0_DOMAIN}/"
    if not issuer:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Machine token verification is not configured. Set AUTH0_ISSUER or AUTH0_M2M_ISSUER.",
        )
    return issuer


def _get_required_m2m_audience() -> str:
    audience = settings.AUTH0_M2M_AUDIENCE or settings.AUTH0_AUDIENCE
    if not audience:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Machine token verification is not configured. Set AUTH0_AUDIENCE or AUTH0_M2M_AUDIENCE.",
        )
    return audience


def _get_required_user_issuer() -> str:
    issuer = settings.AUTH0_ISSUER
    if not issuer and settings.AUTH0_DOMAIN:
        issuer = f"https://{settings.AUTH0_DOMAIN}/"
    if not issuer:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="User token verification is not configured. Set AUTH0_ISSUER or AUTH0_DOMAIN.",
        )
    return issuer


def _get_required_user_audience() -> str:
    audience = settings.AUTH0_AUDIENCE or settings.AUTH0_M2M_AUDIENCE
    if not audience:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="User token verification is not configured. Set AUTH0_AUDIENCE.",
        )
    return audience


def _get_jwks_client_for_issuer(issuer: str) -> jwt.PyJWKClient:
    issuer = _issuer_cache_key(issuer)
    cached = _jwks_clients.get(issuer)
    if cached is not None:
        return cached

    with _jwks_clients_lock:
        cached = _jwks_clients.get(issuer)
        if cached is None:
            # cache_keys=True wraps get_signing_key in an LRU cache so the
            # cryptography RSA public-key object is materialized once per kid
            # (until rotation) instead of being rebuilt from the full JWK set
            # on every authenticated request. PyJWT auto-refreshes the JWK set
            # on an unknown kid, so key rotation stays correct.
            cached = jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", cache_keys=True)
            _jwks_clients[issuer] = cached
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
    if not trust_entries:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"{principal_label.title()} token verification is not configured.",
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
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=f"Invalid {principal_label} token payload")

    token_issuer = str(unverified_claims.get("iss") or "").strip()
    if not token_issuer:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=f"Invalid {principal_label} token")

    token_issuer_key = _issuer_cache_key(token_issuer)
    entry = next(
        (candidate for candidate in trust_entries if _issuer_cache_key(candidate.issuer) == token_issuer_key),
        None,
    )
    if entry is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=f"Invalid {principal_label} token")

    jwks_client = _get_jwks_client_for_issuer(entry.issuer)
    signing_key = await run_with_timeout(
        lambda: jwks_client.get_signing_key_from_jwt(token),
        timeout=15,
        timeout_type="general",
        wrap_errors=False,
    )
    claims = jwt.decode(
        token,
        signing_key.key,
        algorithms=settings.AUTH0_ALGORITHMS,
        audience=list(entry.audiences),
        issuer=token_issuer,
    )
    if not isinstance(claims, dict):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=f"Invalid {principal_label} token payload")
    return claims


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
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Machine token has expired") from None
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid machine token") from exc
    except Exception as exc:
        logger.error(f"Machine token verification failed: {exc}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify machine token at this time.",
        ) from exc

    if not isinstance(claims, dict):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid machine token payload")
    if not _is_machine_token_payload(claims):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=MACHINE_TOKEN_CLASSIFICATION_DETAIL,
        )

    required_scope = (settings.AUTH0_M2M_REQUIRED_SCOPE or "").strip()
    token_scopes = _extract_token_scopes(claims)
    if required_scope and required_scope not in token_scopes:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Machine token is missing required scope: {required_scope}",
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
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User token has expired") from None
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid user token") from exc
    except Exception as exc:
        logger.error(f"User token verification failed: {exc}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify user token at this time.",
        ) from exc

    if not isinstance(claims, dict):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid user token payload")
    if _is_machine_token_payload(claims):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=MACHINE_TOKEN_ON_USER_PATH_DETAIL,
        )
    return claims


def _extract_token_scopes(claims: dict) -> list[str]:
    scopes: list[str] = []
    raw_scope = claims.get("scope")
    if isinstance(raw_scope, str):
        scopes.extend(scope for scope in raw_scope.split() if scope)
    raw_permissions = claims.get("permissions")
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


_AUTH0_TO_BILLING_PRINCIPAL: dict[str, PrincipalType] = {
    "user": "human",
    "machine": "service",
}


def _apply_usage_context(*, user_id: str, auth0_principal_type: str) -> None:
    """Populate the usage-tracking ContextVars from a resolved principal.

    Translates the auth-layer ``principal_type`` (``"user"`` / ``"machine"``)
    into the billing-layer vocabulary (``"human"`` / ``"service"``). The
    ``"system"`` state is reserved for unauthenticated background tasks and
    is never set here — it's the default on the ContextVar.

    Fails loud on an unknown ``auth0_principal_type`` rather than silently
    defaulting; a new principal kind added upstream must be mapped
    explicitly so billing attribution doesn't regress to "system" on a
    real call.
    """
    billing_type = _AUTH0_TO_BILLING_PRINCIPAL.get(auth0_principal_type)
    if billing_type is None:
        raise ValueError(f"Unknown Auth0 principal_type for usage context: {auth0_principal_type!r}")
    request_user_id.set(user_id)
    request_principal_type.set(billing_type)


def _apply_tenant_context(tenant_name: str, *, user_id: str, invalid_detail: str) -> str:
    """Bind both tenant ContextVars for the request from a resolved principal.

    The framework keeps two independent tenant ContextVars: the DB-routing one
    (``framework.database.connection._current_tenant``, set via
    ``set_current_tenant``) and the tool-execution one
    (``framework.context.tool_context.current_tenant_id``, set via
    ``set_tenant_context``). Tenant-scoped reads such as
    ``ResultCache``/``clear_conversation`` resolve through the latter and fail
    closed (cache miss / skipped purge) when it is unset.

    Endpoints that route through ``set_request_tool_context`` bind both, but the
    ``conversations.py`` cached-result GET and DELETE handlers (and the
    scheduled-wake worker) do not, so binding the tool-context tenant here — the
    single point every authenticated principal already passes through for DB
    tenant binding — keeps the two vars consistent on every authenticated path.
    The per-endpoint ``set_request_tool_context`` call remains valid and
    idempotent on top of this.
    """
    try:
        tenant_name = validate_tenant_name(tenant_name)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=invalid_detail) from exc

    try:
        set_current_tenant(tenant_name)
        set_tenant_context(tenant_name, user_id)
    except (RuntimeError, ValueError) as exc:
        logger.error(f"Failed to set tenant context for tenant {tenant_name}: {exc}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to initialize tenant context for this request.",
        ) from exc
    return tenant_name


async def _get_machine_principal(request: Request, token: str, claims: dict | None = None) -> Auth0User:
    claims = claims or await _verify_machine_token(token)

    header_tenant_name = _normalize_non_empty_header(
        request.headers.get(SNC_TENANT_HEADER),
        header_name=SNC_TENANT_HEADER,
    )
    user_id = _normalize_non_empty_header(request.headers.get(SNC_USERID_HEADER), header_name=SNC_USERID_HEADER)
    token_tenant = _extract_machine_token_tenant(claims)
    if not token_tenant:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Machine token is missing required tenant claim.",
        )
    if token_tenant != header_tenant_name:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Machine token tenant claim does not match {SNC_TENANT_HEADER} header.",
        )
    tenant_name = _apply_tenant_context(
        token_tenant,
        user_id=user_id,
        invalid_detail="Machine token includes an invalid tenant claim.",
    )

    client_id = str(claims.get("azp") or claims.get("client_id") or "").strip() or None
    subject = str(claims.get("sub") or "").strip() or None
    display_name = client_id or user_id

    _apply_usage_context(user_id=user_id, auth0_principal_type="machine")

    return Auth0User(
        auth0_user_id=user_id,
        email=None,
        tenant_name=tenant_name,
        name=display_name,
        principal_type="machine",
        auth0_client_id=client_id,
        token_subject=subject,
        token_scopes=_extract_token_scopes(claims),
    )


async def _build_user_principal(
    claims: dict,
    *,
    raw_token: str,
) -> Auth0User:
    user_info = parse_special_keys(dict(claims))

    auth0_user_id = str(user_info.get("sub") or "").strip()
    if not auth0_user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token: missing user ID")

    email = user_info.get("email")
    email = email.strip() if isinstance(email, str) and email.strip() else None
    name = (
        user_info.get("name")
        or " ".join(
            [
                (user_info.get("given_name") or "").strip(),
                (user_info.get("family_name") or "").strip(),
            ]
        ).strip()
        or user_info.get("nickname")
        or None
    )

    # Extract tenant from custom claims (matches core API)
    claim_data = user_info.get(AUTH0_CLAIM_KEY, {})
    tenant_name = claim_data.get("tenant")
    if not tenant_name:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is not associated with a tenant. Contact your administrator.",
        )
    try:
        tenant_name = _apply_tenant_context(
            tenant_name,
            user_id=auth0_user_id,
            invalid_detail="User account has an invalid tenant mapping. Contact your administrator.",
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            logger.warning(f"Rejecting invalid tenant claim for user {auth0_user_id}")
        raise

    _apply_usage_context(user_id=auth0_user_id, auth0_principal_type="user")

    return Auth0User(
        auth0_user_id=auth0_user_id,
        email=email,
        tenant_name=tenant_name,
        name=name,
        token_scopes=_extract_token_scopes(user_info),
        raw_token=raw_token,
    )


def parse_special_keys(payload: dict) -> dict:
    """
    Parse Auth0 custom claims with the configured namespace prefix.

    Converts namespaced claims to dot-notation under the AUTH0_CLAIM_KEY.
    Matches core API pattern.
    """
    existing_claims = payload.get(AUTH0_CLAIM_KEY)
    payload[AUTH0_CLAIM_KEY] = dict(existing_claims) if isinstance(existing_claims, dict) else {}

    # An empty prefix would make ``startswith("")`` match every key and move the
    # entire payload (sub, email, name, …) into the nested claim dict, breaking
    # auth. Skip the rewrite when the namespace is unconfigured.
    prefixes = _claim_prefixes()
    if not prefixes:
        return payload

    for key in list(payload.keys()):
        for prefix in prefixes:
            if key.startswith(prefix):
                parsed_key = key.removeprefix(prefix).lstrip("/")
                if parsed_key:
                    payload[AUTH0_CLAIM_KEY][parsed_key] = payload[key]
                    del payload[key]
                break

    return payload


def _get_dev_user() -> Auth0User:
    """
    Get a mock user for dev mode authentication bypass.

    Returns a consistent dev user for local testing and integration tests.
    Uses valid UUIDs (must be exactly 36 characters).

    Override DEV_USER_NAME and DEV_USER_EMAIL environment variables to customize.
    """
    tenant_name = os.environ.get("DEV_TENANT_NAME")
    if not tenant_name:
        # Default dev tenant DB to whatever DATABASE_URL points at (local convenience).
        try:
            from urllib.parse import urlparse

            db_url = os.environ.get("DATABASE_URL", "")
            parsed = urlparse(db_url)
            db_name = (parsed.path or "").lstrip("/")
            tenant_name = db_name or "seed"
        except ValueError as e:
            logger.warning(f"Failed to parse tenant from DATABASE_URL, defaulting to 'seed': {e}")
            tenant_name = "seed"
    return Auth0User(
        auth0_user_id="dev|local-dev-user",
        email=os.environ.get("DEV_USER_EMAIL", "dev@localhost"),
        tenant_name=tenant_name,
        name=os.environ.get("DEV_USER_NAME", "Dev User"),
    )


async def get_current_user(credentials: HTTPAuthorizationCredentials | None = Depends(security)) -> Auth0User:
    """
    FastAPI dependency to get current authenticated user.

    Resolution path:
    1. Verify the JWT locally with Auth0 JWKS
    2. Resolve user profile and tenant claims from the verified JWT payload
    3. Apply tenant context for downstream database routing

    In dev mode (DEV_AUTH_BYPASS=true), returns a mock dev user without
    requiring authentication. This is useful for local development and
    integration testing.

    Args:
        credentials: HTTP Bearer token credentials

    Returns:
        Auth0User with user and tenant information

    Raises:
        HTTPException: If authentication fails
    """
    # Dev mode bypass:
    # - If no credentials are provided, allow local/dev flows to proceed with a mock user.
    # - If credentials ARE provided, prefer real Auth0-derived identity (dynamic per user).
    if settings.DEV_AUTH_BYPASS and not credentials:
        logger.debug("Dev auth bypass enabled (no credentials) - returning mock dev user")
        dev_user = _get_dev_user()
        _apply_tenant_context(
            dev_user.tenant_name,
            user_id=dev_user.auth0_user_id,
            invalid_detail="Dev bypass tenant is invalid.",
        )
        _apply_usage_context(user_id=dev_user.auth0_user_id, auth0_principal_type="user")
        return dev_user

    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    access_token = credentials.credentials
    token = access_token.replace("Bearer ", "") if access_token.startswith("Bearer ") else access_token

    verified_claims = await _verify_user_token(token)
    return await _build_user_principal(
        verified_claims,
        raw_token=token,
    )


async def get_current_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> Auth0User:
    """
    FastAPI dependency that accepts either a normal Auth0 user token or a
    verified Auth0 client-credentials machine token with explicit tenant headers.

    Machine principals are tenant-contextual and require `snc-tenant` + `snc-userid`.
    If a machine token carries a tenant claim, it must match the requested tenant header.
    """
    if settings.DEV_AUTH_BYPASS and not credentials:
        logger.debug("Dev auth bypass enabled (no credentials) - returning mock dev user principal")
        dev_user = _get_dev_user()
        _apply_tenant_context(
            dev_user.tenant_name,
            user_id=dev_user.auth0_user_id,
            invalid_detail="Dev bypass tenant is invalid.",
        )
        _apply_usage_context(user_id=dev_user.auth0_user_id, auth0_principal_type="user")
        return dev_user

    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    access_token = credentials.credentials
    token = access_token.replace("Bearer ", "") if access_token.startswith("Bearer ") else access_token

    # Read the (unverified) claims once to pick the correct verifier instead of
    # always verifying as a user and re-verifying as a machine on failure. The
    # ``gty``/``sub`` fields that classify a token are signature-independent, so
    # this only routes the request — every accept/reject outcome is still
    # decided by a single signed verification below. A non-machine or
    # undecodable payload falls through to the unchanged user→machine path.
    try:
        unverified_claims = jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_aud": False,
                "verify_iss": False,
            },
        )
    except jwt.InvalidTokenError:
        unverified_claims = None

    if isinstance(unverified_claims, dict) and _is_machine_token_payload(unverified_claims):
        machine_claims = await _verify_machine_token(token)
        return await _get_machine_principal(request, token, claims=machine_claims)

    try:
        user_claims = await _verify_user_token(token)
    except HTTPException as user_exc:
        try:
            machine_claims = await _verify_machine_token(token)
        except HTTPException as machine_exc:
            if (
                machine_exc.status_code == status.HTTP_403_FORBIDDEN
                and machine_exc.detail == MACHINE_TOKEN_CLASSIFICATION_DETAIL
            ):
                raise user_exc from machine_exc
            raise machine_exc from user_exc
        return await _get_machine_principal(request, token, claims=machine_claims)

    auth0_user_id = str(user_claims.get("sub") or "").strip()
    if not auth0_user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token: missing user ID")
    return await _build_user_principal(
        user_claims,
        raw_token=token,
    )


async def get_optional_user(credentials: HTTPAuthorizationCredentials | None = Depends(security)) -> Auth0User | None:
    """
    FastAPI dependency to get current user, or None if not authenticated.

    This is useful for endpoints that work both with and without authentication.
    In dev mode (DEV_AUTH_BYPASS=true), returns the mock dev user when no
    credentials are provided; real credentials are preferred when present.

    Args:
        credentials: HTTP Bearer token credentials

    Returns:
        Auth0User if authenticated, None otherwise
    """
    # Dev mode bypass only when no real credentials are provided
    if settings.DEV_AUTH_BYPASS and not credentials:
        dev_user = _get_dev_user()
        _apply_tenant_context(
            dev_user.tenant_name,
            user_id=dev_user.auth0_user_id,
            invalid_detail="Dev bypass tenant is invalid.",
        )
        _apply_usage_context(user_id=dev_user.auth0_user_id, auth0_principal_type="user")
        return dev_user

    if not credentials:
        return None

    return await get_current_user(credentials)
