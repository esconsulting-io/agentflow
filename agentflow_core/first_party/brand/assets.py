"""Tenant brand asset writes and website autofill."""

from __future__ import annotations

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.brand_values import has_brand_value
from agentflow_core.content_sources.first_party import BRAND_MODULE, first_party_enabled
from agentflow_core.database.connection import (
    get_current_tenant,
    get_database,
    set_current_tenant,
)
from agentflow_core.first_party.brand import fonts, require_brand_capability
from agentflow_core.first_party.brand.brand_profile_service import (
    get_persisted_brand_profile,
    render_and_persist_brand_skill,
    update_brand_profile,
    validate_brand_rendering,
)
from agentflow_core.first_party.brand.overview import BRAND_PROFILE_FIELDS
from agentflow_core.first_party.brand.website import suggest_brand_profile_from_url
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.security.url_safety import assert_url_fetch_allowed
from agentflow_core.settings.tenant_config_service import invalidate_tenant_cache
from agentflow_core.settings.tenant_config_store import (
    BRAND_ASSET_FIELDS,
    TENANT_CONFIG_ID,
    get_persisted_brand_assets,
)
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.db_session import write_scope

logger = get_logger()


def _redacted_error_message(exc: Exception) -> str:
    return redact_text(str(exc), max_chars=512)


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

    await _write_brand_assets(set_clauses, {**validated, "id": TENANT_CONFIG_ID, "updated_by": updated_by})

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

    if profile_written and "typography" in profile_fields:
        await fonts.sync_fonts(tenant, suggestion.detected_fonts)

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
