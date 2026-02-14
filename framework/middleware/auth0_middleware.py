"""
Auth0 JWT authentication middleware for FastAPI.

This middleware validates Auth0 tokens with DynamoDB caching to avoid rate limits.
Matches the EXACT pattern used in the main Syncly API (user/index.ts):
- Decode JWT locally to extract user ID
- Check DynamoDB cache (30 minute TTL)
- Only call Auth0 /userinfo if cache miss or expired
- Cache result in DynamoDB for future requests
"""

from __future__ import annotations

import asyncio
import os
import threading
from typing import Optional, TYPE_CHECKING
from datetime import datetime, timedelta, timezone
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
import requests
import jwt
import boto3

if TYPE_CHECKING:
    from framework.database.tenant_database import TenantDatabase

from config.settings import settings
from framework.logging.enhanced_logger import get_logger
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()

# Lazy import boto3 to avoid dependency issues
_dynamodb = None
_dynamodb_lock = threading.Lock()


def _now_ms() -> int:
    """Milliseconds since epoch (UTC). Used for cache TTL comparisons."""
    return int(datetime.now(timezone.utc).timestamp() * 1000)

def get_dynamodb():
    """
    Get or create DynamoDB Document client.
    
    Uses DynamoDBDocument (document client) for automatic serialization/deserialization,
    matching the exact pattern in Syncly API (user/index.ts).
    """
    global _dynamodb
    if _dynamodb is None:
        with _dynamodb_lock:
            if _dynamodb is None:
                try:
                    # Use same AWS credentials as S3 service
                    aws_access_key_id = os.getenv("AWS_ACCESS_KEY_ID")
                    aws_secret_access_key = os.getenv("AWS_SECRET_ACCESS_KEY")
                    aws_region = os.getenv("AWS_REGION", "us-east-1")

                    if aws_access_key_id and aws_secret_access_key:
                        dynamodb_resource = boto3.resource(
                            "dynamodb",
                            region_name=aws_region,
                            aws_access_key_id=aws_access_key_id,
                            aws_secret_access_key=aws_secret_access_key,
                        )
                    else:
                        # Fallback to default credentials (IAM role, etc.)
                        dynamodb_resource = boto3.resource(
                            "dynamodb", region_name=aws_region
                        )

                    # Get table reference (document client interface)
                    _dynamodb = dynamodb_resource.Table(USER_TENANTS_TABLE)

                    logger.info(
                        f"DynamoDB document client initialized for table: {USER_TENANTS_TABLE}"
                    )
                except Exception as e:
                    logger.warning(f"Failed to initialize DynamoDB client: {e}")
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


# HTTP Bearer token security scheme
security = HTTPBearer(auto_error=False)

# Auth0 custom claims prefix (matches Syncly API)
AUTH0_KEY_PREFIX = 'https://syncly.us/'

# Cache TTL: 30 minutes (matches Syncly API pattern)
CACHE_TTL_MINUTES = 30

# DynamoDB table name (configurable via env var, defaults to next environment)
USER_TENANTS_TABLE = os.getenv('USER_TENANTS_TABLE', 'user-tenants-next')


async def read_user_cache(auth0_user_id: str) -> dict | None:
    """
    Read cached user info from DynamoDB.
    
    EXACT match to Syncly API (user/index.ts readUserData + getUser):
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
            response = table.get_item(Key={'userId': auth0_user_id})
            return response.get('Item')
        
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
        
        last_updated = item.get('lastUpdated')
        if not last_updated:
            logger.debug(f"DynamoDB cache has no lastUpdated for {auth0_user_id[:16]}...")
            return None
        
        # Check if cache is expired (matches: existing.Item.lastUpdated + thirtyMinutes < threshold)
        if last_updated + thirty_minutes_ms < threshold:
            logger.debug(f"DynamoDB cache expired for {auth0_user_id[:16]}...")
            return None
        
        # Extract userInfo (document client already deserialized it)
        user_info = item.get('userInfo')
        if not user_info:
            logger.debug(f"DynamoDB cache has no userInfo for {auth0_user_id[:16]}...")
            return None
        
        cache_age_ms = threshold - last_updated
        logger.debug(f"DynamoDB cache hit for {auth0_user_id[:16]}... (age: {cache_age_ms/1000:.0f}s)")
        return user_info
        
    except Exception as e:
        logger.warning(f"Failed to read DynamoDB cache: {e}")
        return None


async def write_user_cache(auth0_user_id: str, user_info: dict) -> None:
    """
    Write user info to DynamoDB cache.
    
    EXACT match to Syncly API (user/index.ts writeUserData):
    - Uses document client for automatic serialization
    - Writes userInfo, tenant, userId, and lastUpdated fields
    - Timestamp calculation matches Syncly exactly
    
    Args:
        auth0_user_id: Auth0 user ID (e.g., "auth0|...")
        user_info: User info from Auth0 to cache (already has 'sub' and 'syncly.tenant')
    """
    table = get_dynamodb()
    if not table:
        logger.debug("DynamoDB not available, skipping cache write")
        return
    
    try:
        last_updated = _now_ms()
        
        # Extract tenant from syncly claims (matches: tenant: userInfo.syncly.tenant)
        tenant = user_info.get('syncly', {}).get('tenant', 'default')
        
        def write_to_dynamo():
            table.put_item(
                Item={
                    'userInfo': user_info,
                    'tenant': tenant,
                    'userId': user_info.get('sub', auth0_user_id),  # Use 'sub' from userInfo
                    'lastUpdated': last_updated
                }
            )
        
        # Run DynamoDB call in thread pool (document client handles serialization)
        await run_with_timeout(write_to_dynamo, timeout_type="general", wrap_errors=False)
        logger.debug(f"Updated DynamoDB cache for {auth0_user_id[:16]}...")
        
    except Exception as e:
        logger.warning(f"Failed to write DynamoDB cache: {e}")


async def get_user_info_from_auth0(access_token: str) -> dict:
    """
    Get user info from Auth0 by calling /userinfo endpoint.
    
    EXACT match to Syncly API (user/index.ts getUserInfo):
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
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="Auth0 not configured. Set AUTH0_DOMAIN in environment."
        )
    
    # Build auth0 base URL
    auth0_base = f"https://{settings.AUTH0_DOMAIN}"
    
    try:
        def _call_userinfo():
            return requests.get(
                f"{auth0_base}/userinfo",
                headers={
                    "Authorization": (
                        access_token
                        if access_token.startswith("Bearer")
                        else f"Bearer {access_token}"
                    ),
                    "Accept": "application/json",
                    "User-Agent": "AgentFlow",
                },
                timeout=10,
            )

        response = await run_with_timeout(
            _call_userinfo,
            timeout=15,
            timeout_type="general",
            wrap_errors=False,
        )
        
        if response.status_code == 401:
            # Don't log 401s (matches Syncly pattern)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token"
            )
        
        if response.status_code != 200:
            # Log other errors
            logger.error(f"[Auth0] Issue getting /userinfo: {response.status_code} - {response.text}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Failed to validate token with Auth0"
            )
        
        return response.json()
        
    except HTTPException:
        # Re-raise HTTPExceptions as-is
        raise
    except requests.RequestException as e:
        # Log network errors
        logger.error(f"[Auth0] Failed to call /userinfo: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate token with Auth0"
        )


def parse_special_keys(payload: dict) -> dict:
    """
    Parse Auth0 custom claims with syncly.us prefix.
    
    Converts claims like 'https://syncly.us/tenant' to 'syncly.tenant'.
    Matches Syncly API pattern.
    """
    payload['syncly'] = {}
    
    for key in list(payload.keys()):
        if key.startswith(AUTH0_KEY_PREFIX):
            parsed_key = key.replace(AUTH0_KEY_PREFIX, '')
            payload['syncly'][parsed_key] = payload[key]
            del payload[key]
    
    return payload


def _get_dev_user() -> Auth0User:
    """
    Get a mock user for dev mode authentication bypass.
    
    Returns a consistent dev user for local testing and integration tests.
    Uses valid UUIDs (must be exactly 36 characters).
    
    Override DEV_USER_NAME and DEV_USER_EMAIL environment variables to customize.
    """
    import os
    tenant_name = os.environ.get("DEV_TENANT_NAME")
    if not tenant_name:
        # Default dev tenant DB to whatever DATABASE_URL points at (local convenience).
        try:
            from urllib.parse import urlparse

            db_url = os.environ.get("DATABASE_URL", "")
            parsed = urlparse(db_url)
            db_name = (parsed.path or "").lstrip("/")
            tenant_name = db_name or "seed"
        except Exception:
            tenant_name = "seed"
    return Auth0User(
        auth0_user_id="dev|local-dev-user",
        email=os.environ.get("DEV_USER_EMAIL", "dev@localhost"),
        tenant_name=tenant_name,
        name=os.environ.get("DEV_USER_NAME", "Dev User"),
        auth0_tenant_id=None,
    )


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)
) -> Auth0User:
    """
    FastAPI dependency to get current authenticated user.
    
    Implements Syncly API caching pattern to avoid Auth0 rate limits:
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
        try:
            from framework.database.connection import set_current_tenant

            set_current_tenant(dev_user.tenant_name)
        except Exception:
            pass
        return dev_user
    
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    # Step 1: Decode JWT locally to extract user ID (no Auth0 call needed)
    # Matches Syncly API lines 45-54:
    # const token = this.accessToken.replace('Bearer ', '');
    # const decoded = jwt.decode(token, { complete: true });
    # const userId = decoded?.payload?.sub ?? null;
    access_token = credentials.credentials
    token = access_token.replace('Bearer ', '') if access_token.startswith('Bearer ') else access_token
    
    try:
        decoded = jwt.decode(token, options={"verify_signature": False})
        auth0_user_id = decoded.get("sub")
        
        if not auth0_user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token: missing user ID"
            )
    except (jwt.DecodeError, jwt.InvalidTokenError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token format"
        )
    
    # Step 2: Check database cache (30 minute TTL)
    cached_user_info = await read_user_cache(auth0_user_id)
    
    # Step 3: Only call Auth0 if cache miss or expired
    if cached_user_info:
        user_info = cached_user_info
        logger.debug(f"Using cached user info for {auth0_user_id[:16]}...")
    else:
        # Cache miss - call Auth0 to validate and get user info
        logger.debug(f"Cache miss - calling Auth0 for {auth0_user_id[:16]}...")
        
        # Pass full access_token with "Bearer " prefix (matches Syncly API)
        user_info = await get_user_info_from_auth0(access_token)
        
        # Parse special keys (https://syncly.us/tenant -> syncly.tenant)
        # Matches Syncly API lines 76: const userInfo: any = this.parseSpecialKeys(userInfoResponse);
        user_info = parse_special_keys(user_info)
        
        # Step 4: Cache the result for future requests
        # Matches Syncly API lines 79-80: if (userInfo?.syncly?.tenant) { await this.writeUserData(userInfo); }
        if user_info.get('syncly', {}).get('tenant'):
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
    
    # Extract tenant from syncly custom claims (matches Syncly API)
    syncly_data = user_info.get("syncly", {})
    tenant_name = syncly_data.get("tenant") or "default"
    auth0_tenant_id = syncly_data.get("tenant_id")
    

    
    user = Auth0User(
        auth0_user_id=auth0_user_id,
        email=email,
        tenant_name=tenant_name,
        name=name,
        auth0_tenant_id=auth0_tenant_id,
    )
    # Set request/task-scoped tenant context so any `await get_database()` call
    # transparently uses the correct tenant database.
    try:
        from framework.database.connection import set_current_tenant

        set_current_tenant(tenant_name)
    except Exception:
        pass

    return user


async def get_optional_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)
) -> Auth0User | None:
    """
    FastAPI dependency to get current user, or None if not authenticated.
    
    This is useful for endpoints that work both with and without authentication.
    In dev mode (DEV_AUTH_BYPASS=true), always returns the mock dev user.
    
    Args:
        credentials: HTTP Bearer token credentials
        
    Returns:
        Auth0User if authenticated, None otherwise
    """
    # Check for dev mode bypass
    if settings.DEV_AUTH_BYPASS:
        dev_user = _get_dev_user()
        try:
            from framework.database.connection import set_current_tenant

            set_current_tenant(dev_user.tenant_name)
        except Exception:
            pass
        return dev_user
    
    if not credentials:
        return None
    
    try:
        return await get_current_user(credentials)
    except HTTPException:
        return None


# =============================================================================
# Tenant Database Dependencies
# =============================================================================

async def get_tenant_database(
    current_user: Auth0User = Depends(get_current_user)
) -> "TenantDatabase":
    """
    FastAPI dependency to get tenant-scoped database connection.
    
    1. User is authenticated and tenant extracted from JWT
    2. Database connection is created for that specific tenant
    3. All queries are automatically scoped to tenant's database
    
    Usage in endpoints:
        @router.get("/items")
        async def list_items(
            db: TenantDatabase = Depends(get_tenant_database),
            current_user: Auth0User = Depends(get_current_user),
        ):
            async with db.session() as session:
                # All queries scoped to current_user's tenant database
                ...
    
    Args:
        current_user: Authenticated user from get_current_user dependency
        
    Returns:
        TenantDatabase instance connected to user's tenant database
        
    Raises:
        HTTPException: If tenant database is not available
    """
    from framework.database.tenant_database import TenantDatabase
    
    # Use tenant_name as database name (same as Syncly)
    tenant_name = current_user.tenant_name
    
    try:
        db = TenantDatabase(tenant_name)
        
        # Optionally verify connection on first use
        # (this adds latency but catches config errors early)
        # if not await db.health_check():
        #     raise HTTPException(
        #         status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        #         detail=f"Database not available for tenant"
        #     )
        
        return db
        
    except Exception as e:
        logger.error(f"Failed to create database for tenant '{tenant_name}': {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database service unavailable"
        )


async def get_optional_tenant_database(
    current_user: Auth0User | None = Depends(get_optional_user)
) -> "TenantDatabase | None":
    """
    FastAPI dependency to get tenant database if user is authenticated.
    
    Returns None if user is not authenticated (for endpoints that work
    both with and without authentication).
    
    Args:
        current_user: Optional authenticated user
        
    Returns:
        TenantDatabase if authenticated, None otherwise
    """
    if current_user is None:
        return None
    
    from framework.database.tenant_database import TenantDatabase
    
    try:
        return TenantDatabase(current_user.tenant_name)
    except Exception as e:
        logger.warning(f"Failed to create optional database: {e}")
        return None

