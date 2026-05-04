"""Tenant-scoped configuration accessors.

The ``tenant_config`` table holds a single row per tenant DB with settings
that apply to the whole tenant — today that's ``monthly_budget_usd`` (per-
tenant LLM spend cap that overrides :data:`config.settings.LLM_BUDGET_PER_TENANT`)
plus four brand-asset URLs (``website_url``, ``favicon_url``, ``logo_url``,
``icon_url``) consumed by the ``brand`` skill renderer and the
``customer_website`` KB template binding.

Reads go through a short-TTL in-process cache because the effective cap
is resolved on every LLM call (see
:func:`framework.llm.litellm_service.check_and_reserve_tenant_capacity`) — a DB round
trip per call is too expensive. Writes bust the cache entry for the
tenant they touched so admin edits are visible on the next call, not
after the TTL expires.

The module is the sole writer and primary reader of ``tenant_config``;
other code should go through :func:`get_tenant_monthly_budget` /
:func:`set_tenant_monthly_budget` / :func:`get_brand_assets` /
:func:`update_brand_assets` rather than SELECTing the table directly so
the cache stays coherent.
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import text as sa_text

from framework.database.connection import get_current_tenant, get_database
from framework.logging.enhanced_logger import get_logger
from framework.utils.async_tasks import fire_and_forget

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


_BRAND_ASSET_FIELDS = ("website_url", "favicon_url", "logo_url", "icon_url")


async def get_brand_assets() -> dict[str, str | None]:
    """Return the four brand-asset URLs for the current tenant.

    Always returns a dict with every field present (NULL → ``None``). The
    singleton row is seeded by migration 0030, so no fallback path is
    required.
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text(
                "SELECT website_url, favicon_url, logo_url, icon_url FROM tenant_config WHERE id = CAST(:id AS UUID)"
            ),
            {"id": _SINGLETON_ID},
        )
        row = result.first()
    if row is None:
        return dict.fromkeys(_BRAND_ASSET_FIELDS)
    return {
        "website_url": row.website_url,
        "favicon_url": row.favicon_url,
        "logo_url": row.logo_url,
        "icon_url": row.icon_url,
    }


async def update_brand_assets(
    fields: dict[str, str | None],
    *,
    updated_by: str | None,
    _render: bool = True,
) -> dict[str, str | None]:
    """Partial update of the four brand-asset URLs.

    Only keys present in ``fields`` are written; omitted fields stay as-is.
    Each non-``None`` URL is validated with
    :func:`framework.knowledge.sources.url_safety.assert_url_fetch_allowed`
    before persistence so SSRF guards apply at the storage boundary, not
    only at fetch time.

    When ``website_url`` transitions from NULL → set AND the brand profile
    is still empty, kicks off a fire-and-forget background task that
    fetches the site, asks the LLM for a brand suggestion, and writes the
    suggested fields back into ``brand_profile`` + any still-NULL
    ``tenant_config`` asset URLs. The user can re-run this manually via
    the Brand auto-fill button if the background task fails.

    After every write, re-renders the brand skill (the visual-identity
    reference embeds the asset URLs) and returns the new asset row.

    ``_render`` is an internal escape hatch used by the autofill task
    to skip the per-call render — it issues one render at the end after
    both the profile and the assets are written. See ``_run_brand_autofill``.
    """
    unknown = set(fields) - set(_BRAND_ASSET_FIELDS)
    if unknown:
        raise ValueError(f"Unknown tenant_config asset fields: {sorted(unknown)}")

    if not fields:
        return await get_brand_assets()

    # Lazy import to avoid a module-load cycle: url_safety pulls in aiohttp,
    # which cascades into a heavyweight subgraph that doesn't belong on the
    # config-service hot path.
    from framework.knowledge.sources.url_safety import assert_url_fetch_allowed

    validated: dict[str, str | None] = {}
    for column, value in fields.items():
        if value is None or value == "":
            validated[column] = None
        else:
            validated[column] = await assert_url_fetch_allowed(value)

    previous = await get_brand_assets()

    set_clauses = [f"{column} = :{column}" for column in validated]
    set_clauses.append("updated_by_user_id = :updated_by")
    set_clauses.append("updated_at = NOW()")

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa_text(f"UPDATE tenant_config SET {', '.join(set_clauses)} WHERE id = CAST(:id AS UUID)"),
            {**validated, "id": _SINGLETON_ID, "updated_by": updated_by},
        )
        await session.commit()

    # Bust the in-process cache. The cached value today is just
    # ``monthly_budget_usd``, but ``updated_by_user_id`` / ``updated_at``
    # are shared columns and the module contract is "every writer
    # invalidates" — keep the writers symmetric so adding a future
    # asset-keyed cache entry doesn't silently go stale.
    invalidate_tenant_cache()

    new_assets = await get_brand_assets()

    if _render:
        from framework.services.brand_profile_service import render_and_persist_brand_skill

        await render_and_persist_brand_skill()

    logger.info(
        f"Tenant brand assets updated: fields={sorted(fields)} by={updated_by}",
        event="tenant_config.brand_assets.updated",
        data={"fields": sorted(fields), "updated_by": updated_by},
    )

    if "website_url" in fields and previous["website_url"] is None and new_assets["website_url"] is not None:
        await _maybe_kick_off_brand_autofill(
            tenant=get_current_tenant(),
            website_url=new_assets["website_url"],
            updated_by=updated_by,
        )

    return new_assets


async def _maybe_kick_off_brand_autofill(
    *,
    tenant: str | None,
    website_url: str,
    updated_by: str | None,
) -> None:
    """Fire-and-forget background task: scrape the site, fill brand_profile.

    Skipped if the brand profile is already populated (we never overwrite
    user-curated content).
    """
    from framework.services.brand_profile_service import get_brand_profile

    profile = await get_brand_profile()
    if profile.get("company_name"):
        return  # User has already populated their profile.

    fire_and_forget(
        _run_brand_autofill(tenant, website_url, updated_by),
        description=f"brand-autofill:{tenant or '?'}",
    )


async def _run_brand_autofill(tenant: str | None, website_url: str, updated_by: str | None) -> None:
    """Background coroutine. Best-effort — failures log but never raise.

    Only fills profile / asset columns that are still empty at the moment of
    the write. The user may have manually populated fields between the
    triggering ``website_url`` save and the LLM round-trip; we never
    overwrite their edits.
    """
    from framework.database.connection import set_current_tenant
    from framework.services.brand_profile_service import update_brand_profile
    from framework.services.website_to_brand import suggest_brand_profile_from_url

    if tenant:
        # The ContextVar from the originating request doesn't propagate
        # into create_task. Restore it so DB / LLM calls hit the right
        # tenant database.
        set_current_tenant(tenant)

    try:
        suggestion = await suggest_brand_profile_from_url(website_url)
    except Exception as exc:  # noqa: BLE001 — background task: log + swallow, never propagate
        logger.warning(
            f"Brand autofill fetch failed for {website_url}: {exc}",
            event="tenant_config.brand_assets.autofill.failed",
            data={"url": website_url, "error": str(exc)},
        )
        return

    profile_fields = await _profile_fields_to_fill(suggestion.profile.model_dump())
    write_failures: list[str] = []
    profile_written = False
    assets_written = False
    if profile_fields:
        try:
            # Skip the per-call render — we issue ONE render below after both
            # writes land, so the second update doesn't pay for a redundant
            # full template run + skill upsert.
            await update_brand_profile(profile_fields, updated_by=updated_by, _render=False)
            profile_written = True
        except Exception as exc:  # noqa: BLE001 — background task: log + swallow, never propagate
            write_failures.append("brand_profile")
            logger.warning(
                f"Brand autofill update_brand_profile failed: {exc}",
                event="tenant_config.brand_assets.autofill.failed",
                data={"error": str(exc)},
            )

    asset_fields: dict[str, str | None] = {}
    current_assets = await get_brand_assets()
    for column in ("favicon_url", "logo_url", "icon_url"):
        candidate = getattr(suggestion.assets, column)
        if candidate and current_assets.get(column) is None:
            asset_fields[column] = candidate
    if asset_fields:
        try:
            await update_brand_assets(asset_fields, updated_by=updated_by, _render=False)
            assets_written = True
        except Exception as exc:  # noqa: BLE001 — background task: log + swallow, never propagate
            write_failures.append("brand_assets")
            logger.warning(
                f"Brand autofill update_brand_assets failed: {exc}",
                event="tenant_config.brand_assets.autofill.failed",
                data={"error": str(exc)},
            )

    # Single render covers both writes — keeps the brand skill body in sync
    # without paying for two full template runs.
    if profile_written or assets_written:
        from framework.services.brand_profile_service import render_and_persist_brand_skill

        try:
            await render_and_persist_brand_skill()
        except Exception as exc:  # noqa: BLE001 — background task: log + swallow, never propagate
            write_failures.append("render_brand_skill")
            logger.warning(
                f"Brand autofill render failed: {exc}",
                event="tenant_config.brand_assets.autofill.failed",
                data={"error": str(exc)},
            )

    # Distinct event when a write failed so monitoring/alerting that keys on
    # ``.completed`` doesn't quietly mask partial failures.
    if write_failures:
        logger.warning(
            f"Brand autofill partially completed for {website_url} (failed: {', '.join(write_failures)})",
            event="tenant_config.brand_assets.autofill.partial",
            data={
                "url": website_url,
                "filled_profile_fields": sorted(profile_fields),
                "failed_writes": write_failures,
            },
        )
        return

    logger.info(
        f"Brand autofill completed for {website_url}",
        event="tenant_config.brand_assets.autofill.completed",
        data={"url": website_url, "filled_profile_fields": sorted(profile_fields)},
    )


async def _profile_fields_to_fill(suggestion: dict[str, Any]) -> dict[str, Any]:
    """Pick suggestion fields whose current ``brand_profile`` value is still empty.

    Re-reads the row at write time (not at trigger time) so user edits made
    between the website_url save and the LLM round-trip survive — we only
    fill columns the user hasn't touched.
    """
    from framework.services.brand_profile_service import get_brand_profile

    current = await get_brand_profile()
    return {key: value for key, value in suggestion.items() if value not in (None, [], "") and not current.get(key)}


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
