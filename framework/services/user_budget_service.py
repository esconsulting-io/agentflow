"""Per-user LLM budget configuration accessors.

Rows live in ``user_budget_config`` inside each tenant database and store
optional per-user monthly cap overrides. ``NULL`` (or no row) means inherit
``config.settings.LLM_BUDGET_PER_USER``. Reads use a short TTL cache because
budget checks run in the LLM hot path; writes bust the touched user's cache
entry immediately.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import bindparam, text as sa_text

from framework.budget.audit import audit_budget_change
from framework.database.connection import get_current_tenant, get_database
from framework.logging.enhanced_logger import get_logger
from framework.utils.local_ttl_cache import MISSING, TtlLruCache

logger = get_logger()

_CACHE_TTL_SECONDS = 60.0
_CACHE_MAX_ENTRIES = 1000
_MAX_UNFILTERED_USER_BUDGETS = 500

# ``None`` is a real cached answer here ("this user inherits the tenant
# default"), so reads test the ``MISSING`` sentinel rather than truthiness.
_cache: TtlLruCache[tuple[str, str], float | None] = TtlLruCache(
    max_entries=_CACHE_MAX_ENTRIES, ttl_seconds=_CACHE_TTL_SECONDS
)


def _validate_user_id(user_id: str) -> str:
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("user_id must be a non-empty string")
    if user_id != user_id.strip():
        raise ValueError("user_id must not contain leading or trailing whitespace")
    return user_id


def _tenant_cache_key(user_id: str) -> tuple[str, str]:
    tenant = get_current_tenant()
    if not tenant:
        raise RuntimeError("Tenant ContextVar is not set - cannot resolve user_budget_config cache key")
    return tenant, _validate_user_id(user_id)


def invalidate_user_budget_cache(user_id: str | None = None, tenant: str | None = None) -> None:
    """Drop cached user-budget entries.

    If ``user_id`` is omitted, all entries for ``tenant`` (or the current
    tenant) are cleared. This keeps bulk callers simple while preserving
    narrow invalidation on single-user writes.
    """
    resolved_tenant = tenant or get_current_tenant()
    if not resolved_tenant:
        return
    if user_id is None:
        _cache.delete_where(lambda key: key[0] == resolved_tenant)
        return
    _cache.delete((resolved_tenant, _validate_user_id(user_id)))


async def get_user_monthly_cap(user_id: str) -> float:
    """Return the resolved monthly cap for ``user_id``."""
    from config.settings import LLM_BUDGET_PER_USER

    override = await get_user_monthly_budget(user_id)
    return override if override is not None else LLM_BUDGET_PER_USER


async def get_user_monthly_budget(user_id: str) -> float | None:
    """Return a user's configured cap override, or ``None`` when inheriting."""
    key = _tenant_cache_key(user_id)
    cached = _cache.get(key)
    if cached is not MISSING:
        return cached

    db = await get_database()
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa_text("SELECT monthly_budget_usd FROM user_budget_config WHERE user_id = :user_id"),
            {"user_id": key[1]},
        )
        result = row.first()
    value = float(result[0]) if result is not None and result[0] is not None else None
    _cache.set(key, value)
    return value


async def list_user_monthly_budgets(
    user_ids: list[str] | None = None,
    *,
    limit: int = _MAX_UNFILTERED_USER_BUDGETS,
) -> dict[str, float | None]:
    """Return configured user cap overrides keyed by user id.

    When ``user_ids`` is provided, the result includes those users even when
    they do not have rows yet, with ``None`` values meaning "inherit default".
    Without ``user_ids``, only the most recently updated stored rows are
    returned, capped so an accidental unfiltered admin call cannot scan the
    whole tenant table.
    """
    if user_ids is not None:
        validated_ids = list(dict.fromkeys(_validate_user_id(user_id) for user_id in user_ids))
        if not validated_ids:
            return {}
    else:
        validated_ids = []
    resolved_limit = max(1, min(limit, _MAX_UNFILTERED_USER_BUDGETS))
    db = await get_database()
    async with db.async_session_factory() as session:
        if validated_ids:
            stmt = sa_text(
                """
                SELECT user_id, monthly_budget_usd
                FROM user_budget_config
                WHERE user_id IN :user_ids
                """
            ).bindparams(bindparam("user_ids", expanding=True))
            rows = (await session.execute(stmt, {"user_ids": validated_ids})).mappings().all()
        else:
            result = await session.execute(
                sa_text(
                    """
                    SELECT user_id, monthly_budget_usd
                    FROM user_budget_config
                    ORDER BY updated_at DESC
                    LIMIT :limit
                    """
                ),
                {"limit": resolved_limit},
            )
            rows = result.mappings().all()

    values = {
        str(row["user_id"]): float(row["monthly_budget_usd"]) if row["monthly_budget_usd"] is not None else None
        for row in rows
    }
    if validated_ids:
        for user_id in validated_ids:
            values.setdefault(user_id, None)
    return values


async def set_user_monthly_budget(
    user_id: str,
    value: Decimal | None,
    *,
    updated_by: str,
    request_id: str | None = None,
    reason: str = "Administrative user budget update",
) -> float | None:
    """Upsert a user's monthly LLM cap override."""
    validated_user_id = _validate_user_id(user_id)
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa_text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": "user_budget:" + validated_user_id},
        )
        old_value = await session.scalar(
            sa_text("SELECT monthly_budget_usd FROM user_budget_config WHERE user_id = :user_id"),
            {"user_id": validated_user_id},
        )
        if value is None:
            await session.execute(
                sa_text("DELETE FROM user_budget_config WHERE user_id = :user_id"),
                {"user_id": validated_user_id},
            )
            stored_value = None
        else:
            result = await session.execute(
                sa_text(
                    """
                    INSERT INTO user_budget_config (user_id, monthly_budget_usd, updated_by_user_id, updated_at)
                    VALUES (:user_id, :value, :updated_by, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET
                        monthly_budget_usd = EXCLUDED.monthly_budget_usd,
                        updated_by_user_id = EXCLUDED.updated_by_user_id,
                        updated_at = NOW()
                    RETURNING monthly_budget_usd
                    """
                ),
                {"user_id": validated_user_id, "value": value, "updated_by": updated_by},
            )
            stored_value = result.scalar_one()
        if old_value != stored_value:
            await audit_budget_change(
                session,
                resource_type="user_budget",
                resource_id=validated_user_id,
                actor_id=updated_by,
                request_id=request_id,
                reason=reason,
                old_value={"monthly_budget_usd": str(old_value)} if old_value is not None else None,
                new_value={"monthly_budget_usd": str(stored_value)} if stored_value is not None else None,
            )
        await session.commit()
    stored_budget = float(stored_value) if stored_value is not None else None
    invalidate_user_budget_cache(validated_user_id)
    logger.info(
        f"User monthly budget updated: user_id={validated_user_id} value={stored_budget} by={updated_by}",
        event="user_budget.updated",
        data={"user_id": validated_user_id, "monthly_budget_usd": stored_budget, "updated_by": updated_by},
    )
    return stored_budget
