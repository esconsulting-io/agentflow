"""
Auth0 JWT authentication middleware for FastAPI.

This middleware validates Auth0 tokens with DynamoDB caching to avoid rate limits.
Matches the pattern used in the core API (user/index.ts):
- Decode JWT locally to extract user ID
- Check DynamoDB cache (30 minute TTL)
- Only call Auth0 /userinfo if cache miss or expired
- Cache result in DynamoDB for future requests
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
import threading
from typing import Literal

import boto3
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import httpx
import jwt
from pydantic import BaseModel, Field

from config.settings import AUTH0_CLAIM_KEY, AUTH0_CLAIM_NAMESPACE, settings
from framework.database.connection import set_current_tenant, validate_tenant_name
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import (
    PrincipalType,
    request_principal_type,
    request_user_id,
)
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()

_dynamodb = None
_dynamodb_lock = threading.Lock()
_jwks_clients: dict[str, jwt.PyJWKClient] = {}
_jwks_clients_lock = threading.Lock()
MACHINE_TOKEN_CLASSIFICATION_DETAIL = "Bearer token is not a client-credentials machine token."
MACHINE_TOKEN_ON_USER_PATH_DETAIL = "Bearer token is a client-credentials machine token."


def _now_ms() -> int:
    """Milliseconds since epoch (UTC). Used for cache TTL comparisons."""
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def get_dynamodb():
    """
    Get or create DynamoDB Document client.

    Uses DynamoDBDocument (document client) for automatic serialization/deserialization,
    matching the core API pattern (user/index.ts).

    Init failures fall back to ``None`` and `read_user_cache` /
    `write_user_cache` short-circuit to "no cache". This is correct for
    a cache, but means an IAM/region misconfiguration silently routes
    every authenticated request to Auth0 ``/userinfo`` for the lifetime
    of the process. The init failure logs a single WARNING with the
    full operational context (region, table, credential source,
    exception class) so an alert keyed on this log line is
    self-contained for ops triage.
    """
    global _dynamodb
    if _dynamodb is None:
        with _dynamodb_lock:
            if _dynamodb is None:
                aws_access_key_id = os.getenv("AWS_ACCESS_KEY_ID")
                aws_secret_access_key = os.getenv("AWS_SECRET_ACCESS_KEY")
                aws_region = os.getenv("AWS_REGION", "us-east-1")
                credential_source = "env_vars" if (aws_access_key_id and aws_secret_access_key) else "default_chain"

                try:
                    if credential_source == "env_vars":
                        dynamodb_resource = boto3.resource(
                            "dynamodb",
                            region_name=aws_region,
                            aws_access_key_id=aws_access_key_id,
                            aws_secret_access_key=aws_secret_access_key,
                        )
                    else:
                        dynamodb_resource = boto3.resource("dynamodb", region_name=aws_region)

                    _dynamodb = dynamodb_resource.Table(USER_TENANTS_TABLE)

                    logger.info(
                        f"DynamoDB user-cache client initialized "
                        f"table={USER_TENANTS_TABLE} region={aws_region} credentials={credential_source}"
                    )
                except (ConnectionError, TimeoutError, ValueError, BotoCoreError) as e:
                    # Disabling the user cache routes every authenticated
                    # request to Auth0 /userinfo. Surface enough context for
                    # an ops alert keyed on this line to be actionable
                    # without a separate config lookup.
                    logger.warning(
                        f"DynamoDB user-cache init failed — Auth0 /userinfo will be hit on every request "
                        f"table={USER_TENANTS_TABLE} region={aws_region} credentials={credential_source} "
                        f"error_type={type(e).__name__} error={e}"
                    )
                    _dynamodb = None

    return _dynamodb


class Auth0User(BaseModel):
    """
    Auth0 user information extracted from token.

    Fields:
    - auth0_user_id: Auth0 user ID (e.g., "auth0|...")
    - tenant_name: Tenant name from Auth0 app_metadata (= database name)
    - email: User's email address
    - name: User's display name (optional)
    - auth0_tenant_id: Auth0 tenant ID if available (optional)
    """

    auth0_user_id: str  # Auth0 user ID (e.g., "auth0|...")
    email: str
    tenant_name: str  # Tenant name from Auth0 app_metadata (= database name)
    name: str | None = None
    auth0_tenant_id: str | None = None  # Auth0 tenant ID if available
    principal_type: Literal["user", "machine"] = "user"
    auth0_client_id: str | None = None
    token_subject: str | None = None
    token_scopes: list[str] = Field(default_factory=list)


# HTTP Bearer token security scheme
security = HTTPBearer(auto_error=False)

CACHE_TTL_MINUTES = 30

# DynamoDB table name (configurable via env var, defaults to next environment)
USER_TENANTS_TABLE = os.getenv("USER_TENANTS_TABLE", "user-tenants-next")
SNC_TENANT_HEADER = "snc-tenant"
SNC_USERID_HEADER = "snc-userid"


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
    issuer = issuer.rstrip("/")
    cached = _jwks_clients.get(issuer)
    if cached is not None:
        return cached

    with _jwks_clients_lock:
        cached = _jwks_clients.get(issuer)
        if cached is None:
            cached = jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json")
            _jwks_clients[issuer] = cached
    return cached


def _get_jwks_client() -> jwt.PyJWKClient:
    return _get_jwks_client_for_issuer(_get_required_m2m_issuer())


def _is_machine_token_payload(payload: dict) -> bool:
    grant_type = str(payload.get("gty") or "").strip().lower()
    subject = str(payload.get("sub") or "").strip().lower()
    return grant_type == "client-credentials" or subject.endswith("@clients")


async def _verify_machine_token(token: str) -> dict:
    try:
        issuer = _get_required_m2m_issuer()
        audience = _get_required_m2m_audience()
        jwks_client = _get_jwks_client_for_issuer(issuer)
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
            audience=audience,
            issuer=issuer,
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
        issuer = _get_required_user_issuer()
        audience = _get_required_user_audience()
        jwks_client = _get_jwks_client_for_issuer(issuer)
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
            audience=audience,
            issuer=issuer,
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


def _extract_agentflow_role_scopes(claims: dict) -> list[str]:
    # Only read role markers from the AgentFlow-namespaced custom-claims
    # subdict (`AUTH0_CLAIM_KEY`). Top-level `role`/`roles`/`permissionType`
    # claims are application-agnostic — in a shared Auth0 tenant another
    # app can set them, and treating any of those as "AgentFlow admin"
    # leaks tenant-wide budget/usage admin access cross-app.
    custom_claims = claims.get(AUTH0_CLAIM_KEY)
    if not isinstance(custom_claims, dict):
        return []
    role_values = [
        custom_claims.get("permissionType"),
        custom_claims.get("permission_type"),
        custom_claims.get("role"),
        custom_claims.get("roles"),
    ]
    raw_roles: list[str] = []
    for value in role_values:
        if isinstance(value, str):
            raw_roles.append(value)
        elif isinstance(value, (list, tuple, set)):
            raw_roles.extend(item for item in value if isinstance(item, str))
    if any(role.strip().lower() == "admin" for role in raw_roles):
        return ["agentflow:admin"]
    return []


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


def _apply_tenant_context(tenant_name: str, *, invalid_detail: str) -> str:
    try:
        tenant_name = validate_tenant_name(tenant_name)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=invalid_detail) from exc

    try:
        set_current_tenant(tenant_name)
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
        invalid_detail="Machine token includes an invalid tenant claim.",
    )

    client_id = str(claims.get("azp") or claims.get("client_id") or "").strip() or None
    subject = str(claims.get("sub") or "").strip() or None
    display_name = client_id or user_id

    _apply_usage_context(user_id=user_id, auth0_principal_type="machine")

    return Auth0User(
        auth0_user_id=user_id,
        email=user_id,
        tenant_name=tenant_name,
        name=display_name,
        auth0_tenant_id=None,
        principal_type="machine",
        auth0_client_id=client_id,
        token_subject=subject,
        token_scopes=_extract_token_scopes(claims),
    )


async def _build_user_principal(
    access_token: str,
    auth0_user_id: str,
    *,
    verified_token_scopes: list[str] | None = None,
) -> Auth0User:
    # Step 2: Check database cache (30 minute TTL)
    cached_user_info = await read_user_cache(auth0_user_id)

    # Step 3: Only call Auth0 if cache miss or expired
    if cached_user_info:
        user_info = cached_user_info
        logger.debug(f"Using cached user info for {auth0_user_id[:16]}...")
    else:
        # Cache miss - call Auth0 to validate and get user info
        logger.debug(f"Cache miss - calling Auth0 for {auth0_user_id[:16]}...")

        # Pass full access_token with "Bearer " prefix (matches core API)
        user_info = await get_user_info_from_auth0(access_token)

        # Parse special keys (namespaced claims -> nested dict)
        # Matches core API lines 76: const userInfo: any = this.parseSpecialKeys(userInfoResponse);
        user_info = parse_special_keys(user_info)

        # Step 4: Cache the result for future requests
        # Matches core API lines 79-80: if (userInfo?.tenant) { await this.writeUserData(userInfo); }
        if user_info.get(AUTH0_CLAIM_KEY, {}).get("tenant"):
            await write_user_cache(auth0_user_id, user_info)
        else:
            logger.warning(f"User {auth0_user_id[:16]}... has no tenant - not caching")

    # Extract user information (strict: email must be present; no guessing/fallbacks).
    email = user_info.get("email")
    if not isinstance(email, str) or not email.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is missing required 'email' claim from Auth0 /userinfo",
        )
    email = email.strip()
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
            invalid_detail="User account has an invalid tenant mapping. Contact your administrator.",
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            logger.warning(f"Rejecting invalid tenant claim for user {email}")
        raise
    auth0_tenant_id = claim_data.get("tenant_id")

    _apply_usage_context(user_id=auth0_user_id, auth0_principal_type="user")

    return Auth0User(
        auth0_user_id=auth0_user_id,
        email=email,
        tenant_name=tenant_name,
        name=name,
        auth0_tenant_id=auth0_tenant_id,
        token_scopes=list(
            dict.fromkeys(
                (verified_token_scopes or [])
                + _extract_token_scopes(user_info)
                + _extract_agentflow_role_scopes(user_info)
            )
        ),
    )


async def read_user_cache(auth0_user_id: str) -> dict | None:
    """
    Read cached user info from DynamoDB.

    Matches core API (user/index.ts readUserData + getUser):
    - Uses document client for automatic deserialization
    - Validates 30-minute TTL on lastUpdated field
    - Returns userInfo if cache valid, None otherwise

    Args:
        auth0_user_id: Auth0 user ID (e.g., "auth0|...")

    Returns:
        Cached user info if found and not expired, None otherwise
    """
    table = get_dynamodb()
    if not table:
        logger.debug("DynamoDB not available, skipping cache")
        return None

    try:

        def read_from_dynamo():
            # Matches: const params = { TableName: USER_TENANTS_TABLE, Key: { userId: this.userId } }
            response = table.get_item(Key={"userId": auth0_user_id})
            return response.get("Item")

        # Run DynamoDB call in thread pool (document client already deserializes)
        item = await run_with_timeout(read_from_dynamo, timeout_type="general", wrap_errors=False)

        if not item:
            logger.debug(f"DynamoDB cache miss for {auth0_user_id[:16]}...")
            return None

        # const thirtyMinutes = 60000 * 30;
        # const now = new Date();
        # const threshold = Math.floor(now.getTime()) + now.getTimezoneOffset() * 60;
        thirty_minutes_ms = 60000 * 30
        threshold = _now_ms()

        last_updated = item.get("lastUpdated")
        if not last_updated:
            logger.debug(f"DynamoDB cache has no lastUpdated for {auth0_user_id[:16]}...")
            return None

        # Check if cache is expired (matches: existing.Item.lastUpdated + thirtyMinutes < threshold)
        if last_updated + thirty_minutes_ms < threshold:
            logger.debug(f"DynamoDB cache expired for {auth0_user_id[:16]}...")
            return None

        # Extract userInfo (document client already deserialized it)
        user_info = item.get("userInfo")
        if not user_info:
            logger.debug(f"DynamoDB cache has no userInfo for {auth0_user_id[:16]}...")
            return None

        cache_age_ms = threshold - last_updated
        logger.debug(f"DynamoDB cache hit for {auth0_user_id[:16]}... (age: {cache_age_ms / 1000:.0f}s)")
        return user_info

    except (ConnectionError, TimeoutError, ValueError, NoCredentialsError, ClientError, BotoCoreError) as e:
        logger.warning(f"Failed to read DynamoDB cache: {e}")
        return None


async def write_user_cache(auth0_user_id: str, user_info: dict) -> None:
    """
    Write user info to DynamoDB cache.

    Matches core API (user/index.ts writeUserData):
    - Uses document client for automatic serialization
    - Writes userInfo, tenant, userId, and lastUpdated fields
    - Timestamp calculation matches core API exactly

    Args:
        auth0_user_id: Auth0 user ID (e.g., "auth0|...")
        user_info: User info from Auth0 to cache (already has 'sub' and tenant claims)
    """
    table = get_dynamodb()
    if not table:
        logger.debug("DynamoDB not available, skipping cache write")
        return

    try:
        last_updated = _now_ms()

        # Extract tenant from custom claims
        tenant = user_info.get(AUTH0_CLAIM_KEY, {}).get("tenant", "default")

        def write_to_dynamo():
            # ALWAYS key by the verified `auth0_user_id` from the JWT, NOT
            # by `user_info["sub"]` from /userinfo. read_user_cache looks
            # up by auth0_user_id; if /userinfo ever returns a different
            # `sub` (different format, custom domain, impersonation), the
            # write goes to one key and every subsequent read misses.
            table.put_item(
                Item={
                    "userInfo": user_info,
                    "tenant": tenant,
                    "userId": auth0_user_id,
                    "lastUpdated": last_updated,
                }
            )

        # Run DynamoDB call in thread pool (document client handles serialization)
        await run_with_timeout(write_to_dynamo, timeout_type="general", wrap_errors=False)
        logger.debug(f"Updated DynamoDB cache for {auth0_user_id[:16]}...")

    except (ConnectionError, TimeoutError, ValueError, NoCredentialsError, ClientError, BotoCoreError) as e:
        logger.warning(f"Failed to write DynamoDB cache: {e}")


async def get_user_info_from_auth0(access_token: str) -> dict:
    """
    Get user info from Auth0 by calling /userinfo endpoint.

    Matches core API (user/index.ts getUserInfo):
    - Calls Auth0's /userinfo endpoint with access token
    - Handles 401 silently (doesn't log), other errors get logged
    - Throws error on failure

    Args:
        access_token: Bearer token from request (with or without "Bearer " prefix)

    Returns:
        User info dict from Auth0

    Raises:
        HTTPException: If token is invalid or Auth0 call fails
    """
    if not settings.AUTH0_DOMAIN:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="Auth0 not configured. Set AUTH0_DOMAIN in environment."
        )

    # Build auth0 base URL
    auth0_base = f"https://{settings.AUTH0_DOMAIN}"

    headers = {
        "Authorization": access_token if access_token.startswith("Bearer") else f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": "AgentFlow",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{auth0_base}/userinfo", headers=headers)

        if response.status_code == 401:
            # Don't log 401s (matches core API pattern)
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")

        if response.status_code != 200:
            # Log other errors
            logger.error(f"[Auth0] Issue getting /userinfo: {response.status_code} - {response.text}")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Failed to validate token with Auth0")

        return response.json()

    except HTTPException:
        raise
    except httpx.HTTPError as e:
        # Network-level failures (timeout, DNS, TLS, read error, etc.)
        logger.error(f"[Auth0] Failed to call /userinfo: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate token with Auth0"
        ) from e


def parse_special_keys(payload: dict) -> dict:
    """
    Parse Auth0 custom claims with the configured namespace prefix.

    Converts namespaced claims to dot-notation under the AUTH0_CLAIM_KEY.
    Matches core API pattern.
    """
    payload[AUTH0_CLAIM_KEY] = {}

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
        auth0_tenant_id=None,
    )


async def get_current_user(credentials: HTTPAuthorizationCredentials | None = Depends(security)) -> Auth0User:
    """
    FastAPI dependency to get current authenticated user.

    Implements core API caching pattern to avoid Auth0 rate limits:
    1. Decode JWT locally to get user ID (no Auth0 call)
    2. Check database cache (30 minute TTL)
    3. Only call Auth0 /userinfo if cache miss or expired
    4. Cache result for future requests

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
        set_current_tenant(dev_user.tenant_name)
        _apply_usage_context(user_id=dev_user.auth0_user_id, auth0_principal_type="user")
        return dev_user

    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Step 1: Verify token signature and extract the user ID.
    access_token = credentials.credentials
    token = access_token.replace("Bearer ", "") if access_token.startswith("Bearer ") else access_token

    verified_claims = await _verify_user_token(token)
    auth0_user_id = str(verified_claims.get("sub") or "").strip()
    if not auth0_user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token: missing user ID")

    return await _build_user_principal(
        access_token,
        auth0_user_id,
        verified_token_scopes=_extract_token_scopes(verified_claims) + _extract_agentflow_role_scopes(verified_claims),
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
        set_current_tenant(dev_user.tenant_name)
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
        access_token,
        auth0_user_id,
        verified_token_scopes=_extract_token_scopes(user_claims) + _extract_agentflow_role_scopes(user_claims),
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
        set_current_tenant(dev_user.tenant_name)
        _apply_usage_context(user_id=dev_user.auth0_user_id, auth0_principal_type="user")
        return dev_user

    if not credentials:
        return None

    return await get_current_user(credentials)
