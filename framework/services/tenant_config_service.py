"""Tenant-scoped model settings, web search configuration and brand assets."""

from __future__ import annotations

import json
from typing import cast

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import (
    get_current_tenant,
    get_database,
    require_matching_tenant_identity,
    set_current_tenant,
)
from framework.first_party import BRAND_MODULE, first_party_enabled
from framework.first_party.brand import require_brand_capability
from framework.first_party.brand.website import suggest_brand_profile_from_url
from framework.identity.principal import AuthenticatedPrincipal
from framework.integrations.web_search import validate_web_search_provider
from framework.llm.service_tier import ServiceTier, validate_service_tier
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.security.url_safety import assert_url_fetch_allowed
from framework.services.brand_profile_service import (
    BRAND_PROFILE_FIELDS,
    get_persisted_brand_profile,
    render_and_persist_brand_skill,
    update_brand_profile,
    validate_brand_rendering,
)
from framework.services.brand_value_utils import has_brand_value
from framework.services.catalog_audit_service import record_catalog_mutation
from framework.services.tenant_config_store import BRAND_ASSET_FIELDS, TENANT_CONFIG_ID, get_persisted_brand_assets
from framework.utils.async_tasks import fire_and_forget
from framework.utils.db_session import session_scope, write_scope
from framework.utils.json_types import JsonObject
from framework.utils.local_ttl_cache import MISSING, TtlLruCache
from framework.utils.settings_merge import merge_settings_objects
from framework.utils.validation import is_unpadded_str

logger = get_logger()

_SINGLETON_ID = TENANT_CONFIG_ID


async def get_tenant_chat_settings(*, session: AsyncSession | None = None) -> JsonObject:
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
    settings: JsonObject, *, updated_by: str, replace: bool = False, session: AsyncSession | None = None
) -> JsonObject:
    """Serialize shared PATCH/reset operations on the existing tenant singleton."""
    from framework.services.settings_service import SettingsService

    db = await get_database()
    async with write_scope(db, session) as session:
        existing = (
            await session.execute(
                sa_text("SELECT chat_settings FROM tenant_config WHERE id = CAST(:id AS UUID) FOR UPDATE"),
                {"id": _SINGLETON_ID},
            )
        ).scalar_one()
        merged = (
            settings
            if replace
            else merge_settings_objects(SettingsService._validate_stored_settings(existing), settings)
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


_CACHE_TTL_SECONDS = 60.0

# Both caches are keyed by tenant name, and a single process can be routed
# traffic for any tenant in the installation, so the key space is only as
# bounded as the customer list. An unbounded map here retains one entry per
# tenant ever seen for the life of the worker. The bound makes the worst case
# a DB round trip for the least-recently-used tenant instead of unbounded
# growth; ``None`` is a cached answer in both ("no override configured"), so
# reads test the ``MISSING`` sentinel rather than truthiness.
_CACHE_MAX_ENTRIES = 1024

_service_tier_cache: TtlLruCache[str, ServiceTier | None] = TtlLruCache(
    max_entries=_CACHE_MAX_ENTRIES, ttl_seconds=_CACHE_TTL_SECONDS
)
_web_search_provider_cache: TtlLruCache[str, str | None] = TtlLruCache(
    max_entries=_CACHE_MAX_ENTRIES, ttl_seconds=_CACHE_TTL_SECONDS
)


def _validate_agent_display_name_key(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("agent_name must be a non-empty string")
    if not is_unpadded_str(value):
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
    return require_matching_tenant_identity(tenant)


def invalidate_tenant_cache(tenant: str | None = None) -> None:
    """Drop the cached entry for ``tenant`` (or the current-context tenant).

    Called after writes so the next read hits the DB and sees the new
    value, rather than waiting for the TTL to expire.
    """
    if tenant is None:
        tenant = get_current_tenant()
    if tenant:
        _service_tier_cache.delete(tenant)
        _web_search_provider_cache.delete(tenant)


async def get_tenant_service_tier(*, session: AsyncSession | None = None) -> ServiceTier | None:
    """Return the tenant service-tier override, or ``None`` when unset."""
    tenant = _cache_key()
    # A joined read sees the caller's uncommitted writes, so it neither serves nor fills the shared cache.
    cached = _service_tier_cache.get(tenant) if session is None else MISSING
    if cached is not MISSING:
        return cached

    db = await get_database()
    async with session_scope(db, session) as read_session:
        row = await read_session.execute(
            sa_text("SELECT service_tier FROM tenant_config WHERE id = CAST(:id AS UUID)"),
            {"id": _SINGLETON_ID},
        )
        result = row.first()
    value = validate_service_tier(result[0]) if result is not None else None
    if session is None:
        _service_tier_cache.set(tenant, value)
    return value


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


# Column names are interpolated into UPDATE ... SET, so each clause is looked up from this fixed map.
_BRAND_ASSET_SET_CLAUSES = {column: f"{column} = :{column}" for column in BRAND_ASSET_FIELDS}


async def update_brand_assets(
    fields: dict[str, str | None],
    *,
    updated_by: str | None,
    _render: bool = True,
) -> dict[str, str | None]:
    """Partial update of the four brand-asset URLs.

    Only keys present in ``fields`` are written; omitted fields stay as-is.
    Each non-``None`` URL is validated with
    :func:`framework.security.url_safety.assert_url_fetch_allowed`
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
    validate_brand_rendering()
    unknown = set(fields) - set(BRAND_ASSET_FIELDS)
    if unknown:
        raise ValueError(f"Unknown tenant_config asset fields: {sorted(unknown)}")

    if not fields:
        return await get_persisted_brand_assets()

    # Lazy import to avoid a module-load cycle: url_safety pulls in aiohttp,
    # which cascades into a heavyweight subgraph that doesn't belong on the
    # config-service hot path.
    validated: dict[str, str | None] = {}
    for column, value in fields.items():
        if value is None or value == "":
            validated[column] = None
        else:
            validated[column] = await assert_url_fetch_allowed(value)

    previous = await get_persisted_brand_assets()

    set_clauses = [_BRAND_ASSET_SET_CLAUSES[column] for column in validated]
    set_clauses.append("updated_by_user_id = :updated_by")
    set_clauses.append("updated_at = NOW()")

    await _write_brand_assets(set_clauses, {**validated, "id": _SINGLETON_ID, "updated_by": updated_by})

    # Bust the in-process cache. The cached value today is just
    # ``monthly_budget_usd``, but ``updated_by_user_id`` / ``updated_at``
    # are shared columns and the module contract is "every writer
    # invalidates" — keep the writers symmetric so adding a future
    # asset-keyed cache entry doesn't silently go stale.
    invalidate_tenant_cache()

    new_assets = await get_persisted_brand_assets()

    if _render:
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


async def _write_brand_assets(
    set_clauses: list[str], params: dict[str, str | None], *, session: AsyncSession | None = None
) -> None:
    """Write the brand-asset columns in one transaction (owned, or the caller's when ``session`` is given)."""
    async with write_scope(await get_database(), session) as write_session:
        await write_session.execute(
            # Columns are restricted to BRAND_ASSET_FIELDS above; values stay bound.
            sa_text(f"UPDATE tenant_config SET {', '.join(set_clauses)} WHERE id = CAST(:id AS UUID)"),  # noqa: S608  # nosec B608  # QRY-5[literal-fragment]: set_clauses holds only _BRAND_ASSET_SET_CLAUSES constants
            params,
        )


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
    if not first_party_enabled(BRAND_MODULE):
        return
    require_brand_capability()
    profile = await get_persisted_brand_profile()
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
    if not first_party_enabled(BRAND_MODULE):
        return
    require_brand_capability()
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
            exc_info=True,
        )
        return

    current_profile = await get_persisted_brand_profile()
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
                exc_info=True,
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
                exc_info=True,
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
                exc_info=True,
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


async def set_agent_display_name_override(
    agent_name: str,
    value: str | None,
    *,
    updated_by: str,
    session: AsyncSession | None = None,
    audit_principal: AuthenticatedPrincipal | None = None,
    agent_id: str | None = None,
) -> dict[str, str]:
    """Set or clear the override for ``agent_name`` in the JSONB map.

    ``value=None`` (or an empty/whitespace string) removes the key,
    causing the resolver to fall back to the decorator label. The full
    updated override map is returned so callers can echo it without a
    second read.
    """
    if audit_principal is not None and (
        audit_principal.user_id != updated_by or audit_principal.tenant_name != get_current_tenant() or agent_id is None
    ):
        raise ValueError("Agent identity audit actor does not match the authenticated tenant and writer")
    cleaned = (value or "").strip()
    key = _validate_agent_display_name_key(agent_name)

    # Upsert the singleton row so a missing ``tenant_config`` row doesn't
    # silently swallow the override (UPDATE alone reports success with zero
    # rows affected).
    # ``COALESCE`` on the existing column guards against the
    # (impossible-by-migration-default) NULL case; INSERT supplies an empty
    # map for new rows that we then mutate via the same JSONB concat/delete.
    db = await get_database()
    async with session_scope(db, session) as scoped:
        # Serialize alias writers even when the tenant singleton has not been created yet.
        await scoped.execute(
            sa_text("SELECT pg_advisory_xact_lock(hashtextextended('tenant_config.agent_display_names', 0))")
        )
        if audit_principal is not None:
            before = await scoped.scalar(
                sa_text(
                    "SELECT agent_display_names -> CAST(:key AS text) FROM tenant_config WHERE id=CAST(:id AS uuid)"
                ),
                {"key": key, "id": _SINGLETON_ID},
            )
        if cleaned:
            await scoped.execute(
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
            await scoped.execute(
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
        if audit_principal is not None:
            await record_catalog_mutation(
                scoped,
                audit_principal,
                action="agent.identity.update",
                kind="agent",
                resource_id=cast(str, agent_id),
                before={"display_name_override": before},
                after={"display_name_override": cleaned or None},
            )
        result = await get_agent_display_name_overrides(session=scoped)
        if session is None:
            await scoped.commit()

    if session is None:
        invalidate_tenant_cache()
        logger.info(
            f"Tenant agent display-name override updated: agent={key} by={updated_by}",
            event="tenant_config.agent_display_names.updated",
            data={"agent_name": key, "updated_by": updated_by},
        )
    return result


async def set_tenant_service_tier(
    value: str | None, *, updated_by: str, session: AsyncSession | None = None
) -> ServiceTier | None:
    """Upsert the tenant-level LLM service tier override."""
    validated = validate_service_tier(value)
    db = await get_database()
    async with write_scope(db, session) as write_session:
        result = await write_session.execute(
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
    stored_tier = validate_service_tier(stored_value)
    # A joined write commits with the caller: the 60s cache TTL covers it, as for agent display names.
    if session is None:
        invalidate_tenant_cache()
        logger.info(
            f"Tenant service tier updated: value={stored_tier} by={updated_by}",
            event="tenant_config.service_tier.updated",
            data={"service_tier": stored_tier, "updated_by": updated_by},
        )
    return stored_tier


async def set_tenant_web_search_provider(
    value: str | None, *, updated_by: str, session: AsyncSession | None = None
) -> str | None:
    """Upsert the tenant's selected web search provider; ``None`` clears the selection."""
    validated = validate_web_search_provider(value)
    db = await get_database()
    async with write_scope(db, session) as write_session:
        result = await write_session.execute(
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
    stored_provider = validate_web_search_provider(stored_value)
    # A joined write commits with the caller: the 60s cache TTL covers it, as for agent display names.
    if session is None:
        invalidate_tenant_cache()
        logger.info(
            f"Tenant web search provider updated: value={stored_provider} by={updated_by}",
            event="tenant_config.web_search_provider.updated",
            data={"web_search_provider": stored_provider, "updated_by": updated_by},
        )
    return stored_provider
