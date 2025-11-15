"""
Utilities for tenant and user management.

Provides helper functions for extracting tenant and user context from Auth0,
with caching for performance optimization.
"""

import asyncio
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Cache for default tenant ID (hot path optimization)
_default_tenant_id_cache: str | None = None
_cache_lock = asyncio.Lock()


async def get_default_tenant_id() -> str:
    """
    Get the default tenant ID (cached for performance).
    
    The default tenant is used for:
    - Development without Auth0
    - System-generated conversations
    - Fallback when tenant context is missing
    
    Returns:
        Default tenant UUID
        
    Raises:
        RuntimeError: If default tenant not found in database
    """
    global _default_tenant_id_cache
    
    if _default_tenant_id_cache:
        return _default_tenant_id_cache
    
    async with _cache_lock:
        # Double-check after acquiring lock
        if _default_tenant_id_cache:
            return _default_tenant_id_cache
        
        db = await get_database()
        tenant = await db.get_tenant_by_name("default")
        
        if not tenant:
            raise RuntimeError(
                "Default tenant not found in database. "
                "Run database migrations: alembic upgrade head"
            )
        
        _default_tenant_id_cache = tenant.id
        logger.info(f"Cached default tenant ID: {tenant.id}")
        return tenant.id


async def get_tenant_and_user_from_auth(
    current_user
) -> tuple[str, str | None]:
    """
    Extract tenant_id and user_id from Auth0User.
    
    For Option A (require auth everywhere), this always returns valid IDs.
    For Option B (optional auth), falls back to default tenant.
    
    Args:
        current_user: Auth0User object from middleware or None
        
    Returns:
        (tenant_id, user_id) tuple
        
    Raises:
        RuntimeError: If current_user is None and default tenant not found
    """
    if current_user:
        return (current_user.tenant_id, current_user.user_id)
    else:
        # Fallback to default tenant (for development or optional auth mode)
        default_tenant_id = await get_default_tenant_id()
        return (default_tenant_id, None)


def clear_default_tenant_cache():
    """Clear the default tenant ID cache (useful for testing)."""
    global _default_tenant_id_cache
    _default_tenant_id_cache = None
    logger.debug("Cleared default tenant ID cache")

