"""Tenant web search provider lookup and cache, independent of brand generation."""

from __future__ import annotations

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.connection import (
    get_current_tenant,
    get_database,
    require_matching_tenant_identity,
)
from agentflow_core.provider_catalog.web_search import validate_web_search_provider
from agentflow_core.settings.tenant_config_store import TENANT_CONFIG_ID
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.local_ttl_cache import MISSING, TtlLruCache

_SINGLETON_ID = TENANT_CONFIG_ID


_CACHE_TTL_SECONDS = 60.0


_CACHE_MAX_ENTRIES = 1024


_web_search_provider_cache: TtlLruCache[str, str | None] = TtlLruCache(
    max_entries=_CACHE_MAX_ENTRIES, ttl_seconds=_CACHE_TTL_SECONDS
)


def _cache_key() -> str:
    """Resolve the tenant name for cache keying.

    Raises ``RuntimeError`` when no tenant is set — the same behaviour as
    :func:`framework.database.connection.get_database`. Callers should
    only hit the budget path inside an authenticated request where the
    tenant ContextVar is populated.
    """
    tenant = get_current_tenant()
    if not tenant:
        raise RuntimeError("Tenant ContextVar is not set — cannot resolve tenant_config cache key")
    return require_matching_tenant_identity(tenant)


async def get_tenant_web_search_provider(*, session: AsyncSession | None = None) -> str | None:
    """Return the tenant's selected web search provider, or ``None`` when unset."""
    tenant = _cache_key()
    # A joined read sees the caller's uncommitted writes, so it neither serves nor fills the shared cache.
    cached = _web_search_provider_cache.get(tenant) if session is None else MISSING
    if cached is not MISSING:
        return cached

    db = await get_database()
    async with session_scope(db, session) as read_session:
        row = await read_session.execute(
            sa_text("SELECT web_search_provider FROM tenant_config WHERE id = CAST(:id AS UUID)"),
            {"id": _SINGLETON_ID},
        )
        result = row.first()
    value = validate_web_search_provider(result[0]) if result is not None else None
    if session is None:
        _web_search_provider_cache.set(tenant, value)
    return value
