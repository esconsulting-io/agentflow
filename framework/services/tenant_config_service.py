"""Tenant-scoped configuration accessors.

The ``tenant_config`` table holds a single row per tenant DB with settings
that apply to the whole tenant — today that's just ``monthly_budget_usd``,
the per-tenant LLM spend cap that overrides :data:`config.settings.LLM_BUDGET_PER_TENANT`.

Reads go through a short-TTL in-process cache because the effective cap
is resolved on every LLM call (see
:func:`framework.llm.litellm_service.check_and_reserve_tenant_capacity`) — a DB round
trip per call is too expensive. Writes bust the cache entry for the
tenant they touched so admin edits are visible on the next call, not
after the TTL expires.

The module is the sole writer and primary reader of ``tenant_config``;
other code should go through :func:`get_tenant_monthly_budget` /
:func:`set_tenant_monthly_budget` rather than SELECTing the table
directly so the cache stays coherent.
"""

from __future__ import annotations

import time

from sqlalchemy import text as sa_text

from framework.database.connection import get_current_tenant, get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Fixed UUID for the singleton ``tenant_config`` row — seeded in migration
# 0030_tenant_config so every tenant DB starts with exactly one row.
_SINGLETON_ID = "00000000-0000-0000-0000-000000000001"

# Cache TTL for the effective cap. The budget check runs on every LLM call,
# so a DB round trip per call is unacceptable; 60s of staleness after an
# admin PUT is acceptable and we bust the entry on write anyway.
_CACHE_TTL_SECONDS = 60.0

# Keyed by tenant name (the same key ContextVar identity used across the
# app). Value is ``(monthly_budget_usd | None, expires_at_unix)``.
_cache: dict[str, tuple[float | None, float]] = {}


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
    return tenant


def _cache_get(tenant: str) -> tuple[bool, float | None]:
    """Return ``(hit, value)``. ``hit=False`` when missing or expired."""
    entry = _cache.get(tenant)
    if entry is None:
        return False, None
    value, expires_at = entry
    if time.monotonic() >= expires_at:
        _cache.pop(tenant, None)
        return False, None
    return True, value


def _cache_put(tenant: str, value: float | None) -> None:
    _cache[tenant] = (value, time.monotonic() + _CACHE_TTL_SECONDS)


def invalidate_tenant_cache(tenant: str | None = None) -> None:
    """Drop the cached entry for ``tenant`` (or the current-context tenant).

    Called after writes so the next read hits the DB and sees the new
    value, rather than waiting for the TTL to expire.
    """
    if tenant is None:
        tenant = get_current_tenant()
    if tenant:
        _cache.pop(tenant, None)


async def get_effective_monthly_budget() -> float:
    """Resolved monthly LLM cap with the env-default fallback applied.

    Single source of truth for "the cap actually enforced on LLM calls"
    so the admin dashboard and the enforcement path can't drift apart.
    Equal to the per-tenant override when set, else
    :data:`config.settings.LLM_BUDGET_PER_TENANT`. Future tier
    multipliers / floors / grace amounts should land here so both
    consumers pick them up automatically.
    """
    # Local import to keep this module decoupled from config at module-load
    # time (config.settings is initialised before the framework package).
    from config.settings import LLM_BUDGET_PER_TENANT

    override = await get_tenant_monthly_budget()
    return override if override is not None else LLM_BUDGET_PER_TENANT


async def get_tenant_monthly_budget() -> float | None:
    """Return the per-tenant monthly LLM budget, or ``None`` when unset.

    ``None`` means "inherit the env default" (see
    :data:`config.settings.LLM_BUDGET_PER_TENANT`). Most callers should
    use :func:`get_effective_monthly_budget` instead so the fallback
    stays centralised.

    Reads the short-TTL cache first; falls through to the DB on miss.
    """
    tenant = _cache_key()
    hit, cached = _cache_get(tenant)
    if hit:
        return cached

    db = await get_database()
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa_text("SELECT monthly_budget_usd FROM tenant_config WHERE id = CAST(:id AS UUID)"),
            {"id": _SINGLETON_ID},
        )
        result = row.first()
    value = float(result[0]) if result is not None and result[0] is not None else None
    _cache_put(tenant, value)
    return value


async def set_tenant_monthly_budget(value: float | None, *, updated_by: str) -> float | None:
    """Upsert the per-tenant monthly LLM budget.

    ``value=None`` clears the override so the env default is used again.
    Validation — ``value > 0`` when provided — is the caller's
    responsibility; this function only persists.

    Returns the value that was stored. Busts the cache entry for the
    current tenant so the next read reflects the change.
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text(
                """
                INSERT INTO tenant_config (id, monthly_budget_usd, updated_by_user_id, updated_at)
                VALUES (CAST(:id AS UUID), :value, :updated_by, NOW())
                ON CONFLICT (id) DO UPDATE SET
                    monthly_budget_usd = EXCLUDED.monthly_budget_usd,
                    updated_by_user_id = EXCLUDED.updated_by_user_id,
                    updated_at = NOW()
                RETURNING monthly_budget_usd
                """
            ),
            {"id": _SINGLETON_ID, "value": value, "updated_by": updated_by},
        )
        stored_value = result.scalar_one()
        await session.commit()
    stored_budget = float(stored_value) if stored_value is not None else None
    invalidate_tenant_cache()
    logger.info(
        f"Tenant monthly budget updated: value={stored_budget} by={updated_by}",
        event="tenant_config.budget.updated",
        data={"monthly_budget_usd": stored_budget, "updated_by": updated_by},
    )
    return stored_budget
