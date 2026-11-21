"""Tenant-scoped configuration accessors.

The ``tenant_config`` table holds a single row per tenant DB with settings
that apply to the whole tenant — ``monthly_budget_usd`` (per-tenant LLM spend
cap that overrides :data:`config.settings.LLM_BUDGET_PER_TENANT`), LLM
``service_tier``, the ``web_search_provider`` selection, plus four brand-asset URLs (``website_url``, ``favicon_url``,
``logo_url``, ``icon_url``) consumed by the ``brand`` skill renderer.

Reads go through a short-TTL in-process cache because the service tier is
resolved on every authenticated request (see
``app/middleware/auth0_middleware.py``) — a DB round trip per request is too
expensive. Writes bust the cache entry for the
tenant they touched so admin edits are visible on the next call, not
after the TTL expires.

The module is the sole writer and primary reader of ``tenant_config``;
other code should go through :func:`get_tenant_monthly_budget` /
:func:`set_tenant_monthly_budget` / :func:`get_brand_assets` /
:func:`update_brand_assets` rather than SELECTing the table directly so
the cache stays coherent.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.context.tool_context import get_auth_principal
from framework.database.connection import get_current_tenant, get_database
from framework.execution.scoped_runtime import has_runtime_scope_context, runtime_configuration_document
from framework.integrations.web_search import validate_web_search_provider
from framework.llm.service_tier import ServiceTier, validate_service_tier
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.brand_value_utils import has_brand_value
from framework.utils.async_tasks import fire_and_forget
from framework.utils.db_session import session_scope
from framework.utils.local_ttl_cache import MISSING, TtlLruCache

logger = get_logger()

# Fixed UUID for the singleton ``tenant_config`` row — seeded in migration
# 0030_tenant_config so every tenant DB starts with exactly one row.
_SINGLETON_ID = "00000000-0000-0000-0000-000000000001"


async def get_tenant_chat_settings(*, session: AsyncSession | None = None) -> dict[str, Any]:
    """Read shared preferences without creating state or caching across workers."""
    db = await get_database()
    async with session_scope(db, session) as scoped:
        return (
            await scoped.execute(
                sa_text("SELECT chat_settings FROM tenant_config WHERE id = CAST(:id AS UUID)"),
                {"id": _SINGLETON_ID},
            )
        ).scalar_one()


async def update_tenant_chat_settings(
    settings: dict[str, Any], *, updated_by: str, replace: bool = False
) -> dict[str, Any]:
    """Serialize shared PATCH/reset operations on the existing tenant singleton."""
    from framework.services.settings_service import SettingsService

    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        existing = (
            await session.execute(
                sa_text("SELECT chat_settings FROM tenant_config WHERE id = CAST(:id AS UUID) FOR UPDATE"),
                {"id": _SINGLETON_ID},
            )
        ).scalar_one()
        merged = (
            settings
            if replace
            else SettingsService._deep_merge(SettingsService._validate_stored_settings(existing), settings)
        )
        validated = SettingsService._validate_stored_settings(merged)
        await session.execute(
            sa_text(
                "UPDATE tenant_config SET chat_settings = CAST(:settings AS JSONB), "
                "updated_by_user_id = :updated_by, updated_at = NOW() WHERE id = CAST(:id AS UUID)"
            ),
            {"id": _SINGLETON_ID, "settings": json.dumps(validated), "updated_by": updated_by},
        )
    return validated


# Cache TTL for the tenant cap. The budget check runs on every LLM call,
# so a DB round trip per call is unacceptable; 60s of staleness after an
# admin PUT is acceptable and we bust the entry on write anyway.
_CACHE_TTL_SECONDS = 60.0

# Both caches are keyed by tenant name, and a single process can be routed
# traffic for any tenant in the installation, so the key space is only as
# bounded as the customer list. An unbounded map here retains one entry per
# tenant ever seen for the life of the worker. The bound makes the worst case
# a DB round trip for the least-recently-used tenant instead of unbounded
# growth; ``None`` is a cached answer in both ("no override configured"), so
# reads test the ``MISSING`` sentinel rather than truthiness.
_CACHE_MAX_ENTRIES = 1024

_cache: TtlLruCache[str, float | None] = TtlLruCache(max_entries=_CACHE_MAX_ENTRIES, ttl_seconds=_CACHE_TTL_SECONDS)
_service_tier_cache: TtlLruCache[str, ServiceTier | None] = TtlLruCache(
    max_entries=_CACHE_MAX_ENTRIES, ttl_seconds=_CACHE_TTL_SECONDS
)
_web_search_provider_cache: TtlLruCache[str, str | None] = TtlLruCache(
    max_entries=_CACHE_MAX_ENTRIES, ttl_seconds=_CACHE_TTL_SECONDS
)


def _validate_agent_display_name_key(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("agent_name must be a non-empty string")
    if value != value.strip():
        raise ValueError("agent_name cannot include leading or trailing whitespace")
    return value


def _redacted_error_message(exc: Exception) -> str:
    return redact_text(str(exc), max_chars=512)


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


def invalidate_tenant_cache(tenant: str | None = None) -> None:
    """Drop the cached entry for ``tenant`` (or the current-context tenant).

    Called after writes so the next read hits the DB and sees the new
    value, rather than waiting for the TTL to expire.
    """
    if tenant is None:
        tenant = get_current_tenant()
    if tenant:
        _cache.delete(tenant)
        _service_tier_cache.delete(tenant)
        _web_search_provider_cache.delete(tenant)


async def get_tenant_monthly_cap() -> float:
    """Read the same saved policy cap used by admission and budget settings."""
    from framework.budget.policy_store import get_active_budget_policy_in_session

    db = await get_database()
    async with db.async_session_factory() as session:
        policy = await get_active_budget_policy_in_session(session, policy_id="default")
    return float(policy.document.monthly_cap_usd)


async def get_tenant_monthly_budget() -> float | None:
    """Return the per-tenant monthly cap override, or ``None`` when unset.

    ``None`` means "inherit the env default" (see
    :data:`config.settings.LLM_BUDGET_PER_TENANT`). Most callers should
    use :func:`get_tenant_monthly_cap` instead so the default stays
    centralised.

    Reads the short-TTL cache first; falls through to the DB on miss.
    """
    tenant = _cache_key()
    cached = _cache.get(tenant)
    if cached is not MISSING:
        return cached

    db = await get_database()
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa_text("SELECT monthly_budget_usd FROM tenant_config WHERE id = CAST(:id AS UUID)"),
            {"id": _SINGLETON_ID},
        )
        result = row.first()
    value = float(result[0]) if result is not None and result[0] is not None else None
    _cache.set(tenant, value)
    return value


async def get_tenant_service_tier() -> ServiceTier | None:
    """Return the tenant service-tier override, or ``None`` when unset."""
    tenant = _cache_key()
    cached = _service_tier_cache.get(tenant)
    if cached is not MISSING:
        return cached

    db = await get_database()
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa_text("SELECT service_tier FROM tenant_config WHERE id = CAST(:id AS UUID)"),
            {"id": _SINGLETON_ID},
        )
        result = row.first()
    value = validate_service_tier(result[0]) if result is not None else None
    _service_tier_cache.set(tenant, value)
    return value


async def get_tenant_web_search_provider() -> str | None:
    """Return the tenant's selected web search provider, or ``None`` when unset."""
    tenant = _cache_key()
    cached = _web_search_provider_cache.get(tenant)
    if cached is not MISSING:
        return cached

    db = await get_database()
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa_text("SELECT web_search_provider FROM tenant_config WHERE id = CAST(:id AS UUID)"),
            {"id": _SINGLETON_ID},
        )
        result = row.first()
    value = validate_web_search_provider(result[0]) if result is not None else None
    _web_search_provider_cache.set(tenant, value)
    return value


_BRAND_ASSET_FIELDS = ("website_url", "favicon_url", "logo_url", "icon_url")


def apply_runtime_brand_assets(assets: dict[str, Any], principal: Any) -> dict[str, Any]:
    """Overlay public brand asset URLs from the authenticated scope snapshot."""
    if not has_runtime_scope_context(principal):
        return assets
    effective_config = getattr(principal, "runtime_effective_config", None)
    if not isinstance(effective_config, dict):
        return assets
    branding = effective_config.get("branding") or effective_config.get("brandProfile")
    decision_document = runtime_configuration_document(principal, resource_type="branding")
    has_branding_decision = decision_document is not None
    if decision_document is not None:
        branding = decision_document
    scoped_assets = branding.get("assets") if isinstance(branding, dict) else None
    if not isinstance(scoped_assets, dict) and not has_branding_decision:
        scoped_assets = effective_config.get("brandAssets")
    if not isinstance(scoped_assets, dict):
        return assets
    allowed = set(_BRAND_ASSET_FIELDS)
    overlay = {key: value for key, value in scoped_assets.items() if key in allowed}
    return {**assets, **json.loads(json.dumps(overlay))}


async def get_persisted_brand_assets(*, session: AsyncSession | None = None) -> dict[str, str | None]:
    """Return the tenant-owned brand assets without a runtime scope overlay."""
    db = await get_database()
    async with session_scope(db, session) as read_session:
        result = await read_session.execute(
            sa_text(
                "SELECT website_url, favicon_url, logo_url, icon_url FROM tenant_config WHERE id = CAST(:id AS UUID)"
            ),
            {"id": _SINGLETON_ID},
        )
        row = result.first()
    assets: dict[str, str | None] = (
        dict.fromkeys(_BRAND_ASSET_FIELDS)
        if row is None
        else {
            "website_url": row.website_url,
            "favicon_url": row.favicon_url,
            "logo_url": row.logo_url,
            "icon_url": row.icon_url,
        }
    )
    return assets


async def get_brand_assets(*, session: AsyncSession | None = None) -> dict[str, str | None]:
    """Return brand assets effective for the current authenticated session.

    Tenant defaults are overlaid by the signed runtime scope snapshot when a
    Bridge session supplies one. Persistence and autofill paths deliberately
    use :func:`get_persisted_brand_assets` so session policy can never leak
    back into tenant-owned state.
    """
    return apply_runtime_brand_assets(await get_persisted_brand_assets(session=session), get_auth_principal())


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

    When ``website_url`` is newly set or changed AND at least one
    autofill-managed brand profile field is still empty, kicks off a
    fire-and-forget background task that fetches the site, asks the LLM
    for a brand suggestion, and writes empty profile fields plus still-NULL
    ``tenant_config`` asset URLs. The user can re-run this manually via
    the Brand "Regenerate from website" button if the background task fails.

    After every write, re-renders the brand skill (the visual-identity
    reference embeds the asset URLs) and returns the new asset row.
    """
    unknown = set(fields) - set(_BRAND_ASSET_FIELDS)
    if unknown:
        raise ValueError(f"Unknown tenant_config asset fields: {sorted(unknown)}")

    if not fields:
        return await get_persisted_brand_assets()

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

    previous = await get_persisted_brand_assets()

    set_clauses = [f"{column} = :{column}" for column in validated]
    set_clauses.append("updated_by_user_id = :updated_by")
    set_clauses.append("updated_at = NOW()")

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            # Columns are restricted to _BRAND_ASSET_FIELDS above; values stay bound.
            sa_text(f"UPDATE tenant_config SET {', '.join(set_clauses)} WHERE id = CAST(:id AS UUID)"),  # nosec B608
            {**validated, "id": _SINGLETON_ID, "updated_by": updated_by},
        )
        await session.commit()

    # Bust the in-process cache. The cached value today is just
    # ``monthly_budget_usd``, but ``updated_by_user_id`` / ``updated_at``
    # are shared columns and the module contract is "every writer
    # invalidates" — keep the writers symmetric so adding a future
    # asset-keyed cache entry doesn't silently go stale.
    invalidate_tenant_cache()

    new_assets = await get_persisted_brand_assets()

    if _render:
        from framework.services.brand_profile_service import render_and_persist_brand_skill

        await render_and_persist_brand_skill()

    logger.info(
        f"Tenant brand assets updated: fields={sorted(fields)} by={updated_by}",
        event="tenant_config.brand_assets.updated",
        data={"fields": sorted(fields), "updated_by": updated_by},
    )

    if (
        "website_url" in fields
        and previous["website_url"] != new_assets["website_url"]
        and new_assets["website_url"] is not None
    ):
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

    Skipped only when every autofill-managed profile field already has
    content. A manually entered company name should not block the website
    scan from filling colors, typography, links, or imagery.
    """
    from framework.services.brand_profile_service import BRAND_PROFILE_FIELDS, get_brand_profile

    profile = await get_brand_profile()
    if all(has_brand_value(profile.get(field)) for field in BRAND_PROFILE_FIELDS):
        return  # User has already populated their profile.

    fire_and_forget(
        _run_brand_autofill(tenant, website_url, updated_by),
        description=f"brand-autofill:{tenant or '?'}",
    )


async def _run_brand_autofill(tenant: str | None, website_url: str, updated_by: str | None) -> None:
    """Background coroutine: scrape the site, fill brand_profile + asset URLs.

    Best-effort — every step logs+swallows rather than propagating, since
    fire-and-forget tasks have no caller to surface failures to. The user
    can always re-run synchronously via the "Regenerate from website"
    button if this fails. The trigger guard
    (:func:`_maybe_kick_off_brand_autofill`) skips tenants whose autofill
    fields are already populated, and this writer only fills empty profile
    fields so manually entered values are left alone.

    Profile and asset writes run in independent ``try``/``except`` blocks
    so an asset-write failure doesn't mask a successful profile write
    (and vice versa). Both writes use ``_render=False`` and we issue a
    single ``render_and_persist_brand_skill`` at the end — keeps the
    skill body in sync without paying for two redundant full template
    runs (the first render would be immediately overwritten by the
    second anyway).
    """
    from framework.database.connection import set_current_tenant
    from framework.services.brand_profile_service import (
        get_brand_profile,
        render_and_persist_brand_skill,
        update_brand_profile,
    )
    from framework.services.website_to_brand import suggest_brand_profile_from_url

    if tenant:
        # The ContextVar from the originating request doesn't propagate
        # into create_task. Restore it so DB / LLM calls hit the right
        # tenant database.
        set_current_tenant(tenant)

    try:
        suggestion = await suggest_brand_profile_from_url(website_url)
    except Exception as exc:  # noqa: BLE001 — background task: log + swallow, never propagate
        error_message = _redacted_error_message(exc)
        logger.warning(
            f"Brand autofill scrape failed for {website_url}: {error_message}",
            event="tenant_config.brand_assets.autofill.scrape_failed",
            data={"url": website_url, "error": error_message},
        )
        return

    current_profile = await get_brand_profile()
    profile_fields = {
        k: v
        for k, v in suggestion.profile.model_dump().items()
        if has_brand_value(v) and not has_brand_value(current_profile.get(k))
    }
    profile_written = False
    if profile_fields:
        try:
            await update_brand_profile(profile_fields, updated_by=updated_by, _render=False)
            profile_written = True
        except Exception as exc:  # noqa: BLE001 — background task: log + swallow, never propagate
            error_message = _redacted_error_message(exc)
            logger.warning(
                f"Brand autofill profile write failed for {website_url}: {error_message}",
                event="tenant_config.brand_assets.autofill.profile_write_failed",
                data={"url": website_url, "error": error_message, "fields": sorted(profile_fields)},
            )

    current_assets = await get_persisted_brand_assets()
    asset_fields = {
        col: getattr(suggestion.assets, col)
        for col in ("favicon_url", "logo_url", "icon_url")
        if getattr(suggestion.assets, col) and current_assets.get(col) is None
    }
    asset_written = False
    if asset_fields:
        try:
            await update_brand_assets(asset_fields, updated_by=updated_by, _render=False)
            asset_written = True
        except Exception as exc:  # noqa: BLE001 — background task: log + swallow, never propagate
            error_message = _redacted_error_message(exc)
            logger.warning(
                f"Brand autofill asset write failed for {website_url}: {error_message}",
                event="tenant_config.brand_assets.autofill.asset_write_failed",
                data={"url": website_url, "error": error_message, "fields": sorted(asset_fields)},
            )

    # One render covers both writes. Skip when neither write committed —
    # nothing changed, no point invalidating the prompt-block cache.
    if profile_written or asset_written:
        try:
            await render_and_persist_brand_skill()
        except Exception as exc:  # noqa: BLE001 — background task: log + swallow, never propagate
            error_message = _redacted_error_message(exc)
            logger.warning(
                f"Brand autofill render failed for {website_url}: {error_message}",
                event="tenant_config.brand_assets.autofill.render_failed",
                data={"url": website_url, "error": error_message},
            )

    logger.info(
        f"Brand autofill completed for {website_url}",
        event="tenant_config.brand_assets.autofill.completed",
        data={
            "url": website_url,
            "profile_written": profile_written,
            "asset_written": asset_written,
            "filled_profile_fields": sorted(profile_fields) if profile_written else [],
            "filled_asset_fields": sorted(asset_fields) if asset_written else [],
        },
    )


async def get_agent_display_name_overrides(*, session=None) -> dict[str, str]:
    """Return the full ``{agent_name: display_name}`` override map for this tenant.

    Reads ``tenant_config.agent_display_names`` (JSONB, never NULL — the
    migration defaults to ``'{}'``). Empty map means "no overrides, use
    decorator labels everywhere".

    Returns a fresh ``dict`` per call; callers may mutate the result
    without affecting other readers. Bypasses the monthly-budget cache
    since this column has different write semantics (one tenant write
    affects many agent displays).
    """
    db = await get_database()

    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(
            sa_text("SELECT agent_display_names FROM tenant_config WHERE id = CAST(:id AS UUID)"),
            {"id": _SINGLETON_ID},
        )
        row = result.first()
    if row is None or row[0] is None:
        return {}
    raw = row[0]
    if not isinstance(raw, dict):
        return {}
    return {k: v.strip() for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v.strip()}


async def get_agent_display_name_override(agent_name: str) -> str | None:
    """Return the per-tenant override for ``agent_name``, or ``None`` when unset."""
    overrides = await get_agent_display_name_overrides()
    return overrides.get(agent_name)


async def set_agent_display_name_override(
    agent_name: str,
    value: str | None,
    *,
    updated_by: str,
) -> dict[str, str]:
    """Set or clear the override for ``agent_name`` in the JSONB map.

    ``value=None`` (or an empty/whitespace string) removes the key,
    causing the resolver to fall back to the decorator label. The full
    updated override map is returned so callers can echo it without a
    second read.
    """
    cleaned = (value or "").strip()
    key = _validate_agent_display_name_key(agent_name)

    # Upsert the singleton row so a missing ``tenant_config`` row doesn't
    # silently swallow the override (UPDATE alone reports success with zero
    # rows affected). Mirrors the ``set_tenant_monthly_budget`` pattern.
    # ``COALESCE`` on the existing column guards against the
    # (impossible-by-migration-default) NULL case; INSERT supplies an empty
    # map for new rows that we then mutate via the same JSONB concat/delete.
    db = await get_database()
    async with db.async_session_factory() as session:
        if cleaned:
            await session.execute(
                sa_text(
                    """
                    INSERT INTO tenant_config (id, agent_display_names, updated_by_user_id, updated_at)
                    VALUES (
                        CAST(:id AS UUID),
                        jsonb_build_object(CAST(:key AS text), CAST(:value AS text)),
                        :updated_by,
                        NOW()
                    )
                    ON CONFLICT (id) DO UPDATE SET
                        agent_display_names =
                            COALESCE(tenant_config.agent_display_names, '{}'::jsonb)
                            || jsonb_build_object(CAST(:key AS text), CAST(:value AS text)),
                        updated_by_user_id = EXCLUDED.updated_by_user_id,
                        updated_at = NOW()
                    """
                ),
                {"id": _SINGLETON_ID, "key": key, "value": cleaned, "updated_by": updated_by},
            )
        else:
            # Clearing on a missing singleton is a no-op by construction —
            # there's nothing to remove. Insert an empty row so subsequent
            # reads return the canonical empty map rather than NULL.
            await session.execute(
                sa_text(
                    """
                    INSERT INTO tenant_config (id, agent_display_names, updated_by_user_id, updated_at)
                    VALUES (
                        CAST(:id AS UUID),
                        '{}'::jsonb,
                        :updated_by,
                        NOW()
                    )
                    ON CONFLICT (id) DO UPDATE SET
                        agent_display_names =
                            COALESCE(tenant_config.agent_display_names, '{}'::jsonb) - CAST(:key AS text),
                        updated_by_user_id = EXCLUDED.updated_by_user_id,
                        updated_at = NOW()
                    """
                ),
                {"id": _SINGLETON_ID, "key": key, "updated_by": updated_by},
            )
        await session.commit()

    invalidate_tenant_cache()
    logger.info(
        f"Tenant agent display-name override updated: agent={key} value={cleaned or None} by={updated_by}",
        event="tenant_config.agent_display_names.updated",
        data={"agent_name": key, "value": cleaned or None, "updated_by": updated_by},
    )
    return await get_agent_display_name_overrides()


async def set_tenant_monthly_budget(value: float | None, *, updated_by: str) -> float | None:
    """Upsert the per-tenant monthly LLM budget.

    ``value=None`` clears the override so the env default is used again.
    Validation — ``value > 0`` when provided — is the caller's
    responsibility; this function only persists.

    Returns the value that was stored. Busts the cache entry for the
    current tenant so the next read reflects the change.
    """
    from framework.budget.policy import BudgetPolicyDocument
    from framework.budget.policy_store import (
        BudgetCapOverride,
        ensure_budget_policy_in_session,
        merge_budget_policy_in_session,
        registered_budget_policy_default,
    )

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
        default = registered_budget_policy_default("default")
        await ensure_budget_policy_in_session(session, policy_id="default", default_document=default)
        await merge_budget_policy_in_session(
            session,
            policy_id="default",
            update=lambda document: BudgetPolicyDocument.model_validate(
                {
                    **document.model_dump(),
                    "monthly_cap_usd": stored_value if stored_value is not None else default.monthly_cap_usd,
                }
            ),
            updated_by_user_id=updated_by,
            cap_override=BudgetCapOverride(monthly_budget_usd=stored_value),
        )
        await session.commit()
    stored_budget = float(stored_value) if stored_value is not None else None
    invalidate_tenant_cache()
    logger.info(
        f"Tenant monthly budget updated: value={stored_budget} by={updated_by}",
        event="tenant_config.budget.updated",
        data={"monthly_budget_usd": stored_budget, "updated_by": updated_by},
    )
    return stored_budget


async def set_tenant_service_tier(value: str | None, *, updated_by: str) -> ServiceTier | None:
    """Upsert the tenant-level LLM service tier override."""
    validated = validate_service_tier(value)
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text(
                """
                INSERT INTO tenant_config (id, service_tier, updated_by_user_id, updated_at)
                VALUES (CAST(:id AS UUID), :value, :updated_by, NOW())
                ON CONFLICT (id) DO UPDATE SET
                    service_tier = EXCLUDED.service_tier,
                    updated_by_user_id = EXCLUDED.updated_by_user_id,
                    updated_at = NOW()
                RETURNING service_tier
                """
            ),
            {"id": _SINGLETON_ID, "value": validated, "updated_by": updated_by},
        )
        stored_value = result.scalar_one()
        await session.commit()
    stored_tier = validate_service_tier(stored_value)
    invalidate_tenant_cache()
    logger.info(
        f"Tenant service tier updated: value={stored_tier} by={updated_by}",
        event="tenant_config.service_tier.updated",
        data={"service_tier": stored_tier, "updated_by": updated_by},
    )
    return stored_tier


async def set_tenant_web_search_provider(value: str | None, *, updated_by: str) -> str | None:
    """Upsert the tenant's selected web search provider; ``None`` clears the selection."""
    validated = validate_web_search_provider(value)
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text(
                """
                INSERT INTO tenant_config (id, web_search_provider, updated_by_user_id, updated_at)
                VALUES (CAST(:id AS UUID), :value, :updated_by, NOW())
                ON CONFLICT (id) DO UPDATE SET
                    web_search_provider = EXCLUDED.web_search_provider,
                    updated_by_user_id = EXCLUDED.updated_by_user_id,
                    updated_at = NOW()
                RETURNING web_search_provider
                """
            ),
            {"id": _SINGLETON_ID, "value": validated, "updated_by": updated_by},
        )
        stored_value = result.scalar_one()
        await session.commit()
    stored_provider = validate_web_search_provider(stored_value)
    invalidate_tenant_cache()
    logger.info(
        f"Tenant web search provider updated: value={stored_provider} by={updated_by}",
        event="tenant_config.web_search_provider.updated",
        data={"web_search_provider": stored_provider, "updated_by": updated_by},
    )
    return stored_provider
