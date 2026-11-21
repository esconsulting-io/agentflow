"""Tenant-scoped configuration accessors.

The ``tenant_config`` table holds a single row per tenant DB with settings
that apply to the whole tenant — ``monthly_budget_usd`` (per-tenant LLM spend
cap that overrides :data:`config.settings.LLM_BUDGET_PER_TENANT`), LLM
``service_tier``, the ``web_search_provider`` selection, plus four brand-asset URLs (``website_url``, ``favicon_url``,
``logo_url``, ``icon_url``) consumed by the ``brand`` skill renderer.

Guardrail settings live in the per-tenant ``guardrails`` catalog table
(seeded from ``framework.registry.guardrail_registry`` at bootstrap); the
guardrail accessors in this module read and write that table.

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

from dataclasses import dataclass
import json
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.context.tool_context import get_auth_principal
from framework.database.connection import get_current_tenant, get_database
from framework.execution.scoped_runtime import has_runtime_scope_context, runtime_configuration_document
from framework.guardrails.config import validate_guardrail_config
from framework.guardrails.constants import (
    GUARDRAIL_POLICY_MAX_LENGTH,
    GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH,
)
from framework.guardrails.definition import (
    GUARDRAIL_CADENCES,
    GuardrailCadence,
    GuardrailDefinition,
    GuardrailExecutionMode,
    GuardrailStage,
    empty_guardrail_config_schema,
    is_custom_guardrail_slug,
)
from framework.guardrails.model_probe import probe_guardrail_model
from framework.integrations.web_search import validate_web_search_provider
from framework.llm.service_tier import ServiceTier, validate_service_tier
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.brand_value_utils import has_brand_value
from framework.services.tenant_llm_service import (
    get_available_guardrail_model_ids,
    get_tenant_llm_service,
)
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


def _validate_guardrail_policy(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("policy must be a string")
    if not value.strip():
        raise ValueError("policy cannot be empty")
    if len(value) > GUARDRAIL_POLICY_MAX_LENGTH:
        raise ValueError(f"policy cannot exceed {GUARDRAIL_POLICY_MAX_LENGTH} characters")
    return value


def _validate_guardrail_model(value: object, available_models: tuple[str, ...]) -> str:
    if not isinstance(value, str):
        raise ValueError("model must be a string")
    if not value:
        raise ValueError("model must be a non-empty string")
    if value != value.strip():
        raise ValueError("model cannot include leading or trailing whitespace")
    if value not in available_models:
        allowed = ", ".join(sorted(available_models))
        raise ValueError(f"model must be one of: {allowed}")
    return value


async def _get_available_guardrail_models(tenant: str, *, session: AsyncSession | None = None) -> tuple[str, ...]:
    policy = await get_tenant_llm_service().get_model_policy(tenant, session=session)
    return tuple(sorted(get_available_guardrail_model_ids(policy)))


def _guardrail_setting_with_model_options(
    payload: dict[str, object], available_models: tuple[str, ...]
) -> dict[str, object]:
    model_choices = list(available_models) if payload["evaluator_type"] == "llm" else []
    return {**payload, "available_models": model_choices}


def _validate_guardrail_replacement_message(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("replacement_message must be a string")
    if not value.strip():
        raise ValueError("replacement_message cannot be empty")
    if len(value) > GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH:
        raise ValueError(f"replacement_message cannot exceed {GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH} characters")
    return value


def _validate_guardrail_execution_controls(
    stage: object, cadence_count: object, response_violation_action: object
) -> None:
    if type(cadence_count) is not int or not 1 <= cadence_count <= 10000:
        raise ValueError("cadence_count must be an integer from 1 to 10000")
    if response_violation_action == "correct":
        return
    if response_violation_action != "replace" or stage != "response":
        raise ValueError("Ending a run on violation is available only for response guardrails")


def _validate_guardrail_cadence(value: object) -> GuardrailCadence:
    if value not in GUARDRAIL_CADENCES:
        raise ValueError(f"cadence must be one of {sorted(GUARDRAIL_CADENCES)}")
    return cast(GuardrailCadence, value)


def _guardrail_setting_payload(row: dict[str, object]) -> dict[str, object]:
    """Build the tenant-facing guardrail payload from a ``guardrails`` catalog row."""
    slug = row["slug"]
    if not isinstance(slug, str):
        raise ValueError("Guardrail catalog slug must be a string")
    definition = _guardrail_definition_for_slug(slug)
    config = validate_guardrail_config(definition, row["config"])
    default_config = validate_guardrail_config(definition, row["default_config"])
    return {
        "id": slug,
        "source": "custom" if definition is None else "system",
        "label": row["label"],
        "description": row["description"],
        "stage": row["stage"],
        "execution_mode": row["execution_mode"],
        "evaluator_type": row["evaluator_type"],
        "policy": row["policy"],
        "default_policy": row["default_policy"],
        "replacement_message": row["replacement_message"],
        "default_replacement_message": row["default_replacement_message"],
        "model": row["model"],
        "default_model": row["default_model"],
        "config": config,
        "default_config": default_config,
        "config_schema": definition.config_schema if definition else empty_guardrail_config_schema(),
        "cadence": _validate_guardrail_cadence(row["cadence"]),
        "cadence_count": row.get("cadence_count", 1),
        "response_violation_action": row.get("response_violation_action", "correct"),
        "mandatory": definition.mandatory if definition else False,
        "available": bool(row["available"]),
        "is_custom": bool(row["is_custom"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def agent_guardrail_instance_payload(row: dict[str, object], *, default_model: object) -> dict[str, object]:
    """The editable fields of an agent-owned guardrail instance row, plus whether they differ from the defaults.

    ``default_model`` is the catalog row's ``default_model``: the tenant-resolved default the snapshot started from.
    """
    slug = row["guardrail_slug"]
    if not isinstance(slug, str):
        raise ValueError("Guardrail instance slug must be a string")
    definition = _guardrail_definition_for_slug(slug)
    config = validate_guardrail_config(definition, row["config"])
    return {
        "instance_id": str(row["instance_id"]),
        "policy": row["policy"],
        "replacement_message": row["replacement_message"],
        "model": row["model"],
        "config": config,
        "cadence": _validate_guardrail_cadence(row["cadence"]),
        "cadence_count": row.get("cadence_count", 1),
        "response_violation_action": row.get("response_violation_action", "correct"),
        "is_custom": definition is None
        or (
            row["policy"] != definition.default_policy
            or row["model"] != default_model
            or row["replacement_message"] != definition.default_replacement_message
            or config != definition.default_config
            or row["cadence"] != definition.cadence
            or row.get("cadence_count", 1) != 1
            or row.get("response_violation_action", "correct") != "correct"
        ),
    }


def _guardrail_definitions_by_slug() -> dict[str, GuardrailDefinition]:
    """Return the code-declared guardrail definitions keyed by slug.

    Loaded lazily to avoid an import cycle at module load and to guarantee the
    ``@guardrail`` decorators have fired before the registry is read.
    """
    from framework.guardrails.definitions import load_guardrail_definitions

    return {definition.slug: definition for definition in load_guardrail_definitions()}


def _guardrail_definition_for_slug(slug: str) -> GuardrailDefinition | None:
    if is_custom_guardrail_slug(slug):
        return None
    definition = _guardrail_definitions_by_slug().get(slug)
    if definition is None:
        raise LookupError(f"Guardrail '{slug}' not found")
    return definition


async def require_guardrail_catalog_row(guardrail_id: str) -> dict[str, Any]:
    _guardrail_definition_for_slug(guardrail_id)
    row = await (await get_database()).get_db_guardrail(slug=guardrail_id)
    if row is None:
        raise LookupError(f"Guardrail '{guardrail_id}' not found")
    return row


def _guardrail_rows_by_slug(rows: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    by_slug: dict[str, dict[str, object]] = {}
    for row in rows:
        slug = row["slug"]
        if not isinstance(slug, str):
            raise ValueError("Guardrail catalog slug must be a string")
        if slug in by_slug:
            raise ValueError(f"Duplicate guardrail catalog row: {slug!r}")
        by_slug[slug] = row
    return by_slug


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


async def get_guardrail_settings(*, session: AsyncSession | None = None) -> list[dict[str, object]]:
    """Return complete tenant guardrail settings in code-declared order, without model choices."""
    db = await get_database()
    rows_by_slug = _guardrail_rows_by_slug(await db.list_active_db_guardrails(session=session))
    definitions_by_slug = _guardrail_definitions_by_slug()
    missing = definitions_by_slug.keys() - rows_by_slug.keys()
    custom = [slug for slug in rows_by_slug if is_custom_guardrail_slug(slug)]
    unknown = rows_by_slug.keys() - definitions_by_slug.keys() - set(custom)
    if missing:
        raise RuntimeError(f"Missing guardrail catalog rows: {sorted(missing)}")
    if unknown:
        raise RuntimeError(f"Unknown guardrail catalog rows: {sorted(unknown)}")
    return [_guardrail_setting_payload(rows_by_slug[slug]) for slug in (*definitions_by_slug, *custom)]


async def get_guardrail_setting(guardrail_id: str) -> dict[str, object]:
    """Load one editor row and resolve model choices only for an LLM evaluator."""
    row = await require_guardrail_catalog_row(guardrail_id)
    tenant = get_current_tenant()
    if not tenant:
        raise RuntimeError("Tenant ContextVar is not set — cannot resolve available guardrail models")
    models = await _get_available_guardrail_models(tenant) if row["evaluator_type"] == "llm" else ()
    return _guardrail_setting_with_model_options(_guardrail_setting_payload(row), models)


async def create_guardrail(
    *,
    name: str,
    description: str,
    stage: GuardrailStage,
    execution_mode: GuardrailExecutionMode,
    policy: str,
    model: str,
    replacement_message: str,
    cadence: GuardrailCadence,
    cadence_count: int,
    response_violation_action: str,
    updated_by: str,
) -> dict[str, object]:
    tenant = get_current_tenant()
    if tenant is None:
        raise RuntimeError("Tenant context is required")
    _validate_guardrail_execution_controls(stage, cadence_count, response_violation_action)
    models = await _get_available_guardrail_models(tenant)
    _validate_guardrail_model(model, models)
    rule_id = uuid4()
    slug = f"custom_{rule_id.hex}"
    await probe_guardrail_model(guardrail_id=slug, model=model, tenant=tenant, policy=policy, custom_stage=stage)
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text("""
                INSERT INTO guardrails (
                    id, slug, label, description, stage, execution_mode, evaluator_type, policy, model,
                    replacement_message, cadence, cadence_count, response_violation_action,
                    default_policy, default_model, default_replacement_message, default_cadence,
                    created_by_user_id, updated_by_user_id, is_active
                ) VALUES (
                    :id, :slug, :name, :description, :stage, :execution_mode, 'llm', :policy, :model,
                    :replacement_message, :cadence, :cadence_count, :response_violation_action,
                    :policy, :model, :replacement_message, :cadence, :updated_by, :updated_by, true
                )
                RETURNING *
            """),
            {
                "id": rule_id,
                "slug": slug,
                "name": name,
                "description": description,
                "stage": stage,
                "execution_mode": execution_mode,
                "policy": policy,
                "model": model,
                "replacement_message": replacement_message,
                "cadence": cadence,
                "cadence_count": cadence_count,
                "response_violation_action": response_violation_action,
                "updated_by": updated_by,
            },
        )
        row = dict(result.mappings().one())
        await session.commit()
    return _guardrail_setting_with_model_options(_guardrail_setting_payload(row), models)


async def list_guardrail_models() -> tuple[str, ...]:
    tenant = get_current_tenant()
    if tenant is None:
        raise RuntimeError("Tenant context is required")
    return await _get_available_guardrail_models(tenant)


async def set_guardrail_setting(
    guardrail_id: str,
    *,
    policy: str | None,
    replacement_message: str,
    model: str | None,
    config: dict[str, object],
    cadence: GuardrailCadence,
    updated_by: str,
    available: bool | None = None,
    cadence_count: int = 1,
    response_violation_action: str = "correct",
) -> dict[str, object]:
    """Set one guardrail setting on the catalog row and return the effective setting.

    ``is_custom`` is recomputed against the shipped defaults so a submission
    equal to them reverts the guardrail to its default state. ``available``
    keeps its stored value when ``None``; it gates new assignments and whether a
    non-mandatory guardrail runs for agents that hold it.
    """
    key = guardrail_id
    definition = _guardrail_definition_for_slug(key)
    tenant = get_current_tenant()
    if not tenant:
        raise RuntimeError("Tenant ContextVar is not set — cannot update guardrail settings")
    available_models = (
        await _get_available_guardrail_models(tenant)
        if definition is None or definition.evaluator_type == "llm"
        else ()
    )
    if definition is None or definition.evaluator_type == "llm":
        cleaned_policy = _validate_guardrail_policy(policy)
        cleaned_model = _validate_guardrail_model(model, available_models)
    else:
        if policy is not None or model is not None:
            raise ValueError("Deterministic guardrails do not accept policy or model")
        cleaned_policy = None
        cleaned_model = None
    if available is not None and not isinstance(available, bool):
        raise ValueError("available must be a boolean or null")
    cleaned_config = validate_guardrail_config(definition, config)
    cleaned_replacement_message = _validate_guardrail_replacement_message(replacement_message)
    cleaned_cadence = _validate_guardrail_cadence(cadence)
    db = await get_database()
    if cleaned_model is not None:
        available_models = await _get_available_guardrail_models(tenant)
        cleaned_model = _validate_guardrail_model(cleaned_model, available_models)
    current = await db.get_db_guardrail(slug=key)
    if current is None:
        raise LookupError(f"Guardrail '{key}' not found")
    _validate_guardrail_execution_controls(current["stage"], cadence_count, response_violation_action)
    if (
        cleaned_model is not None
        and cleaned_policy is not None
        and (current["model"] != cleaned_model or current["policy"] != cleaned_policy)
    ):
        await probe_guardrail_model(
            guardrail_id=key,
            model=cleaned_model,
            tenant=tenant,
            policy=cleaned_policy,
            **({"custom_stage": current["stage"]} if definition is None else {}),
        )

    # ``is_custom`` is recomputed in-statement against the row's own ``default_*``
    # columns, the same source GET (``_guardrail_setting_payload``) exposes as the
    # defaults. A submission equal to those defaults reverts the guardrail to its
    # non-custom state. Keeping this on the row (never the in-process registry)
    # means a rolling deploy with changed shipped defaults can't mislabel a row.
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text(
                """
                UPDATE guardrails
                SET
                    policy = CAST(:policy AS text),
                    model = CAST(:model AS text),
                    replacement_message = CAST(:replacement_message AS text),
                    config = CAST(:config AS jsonb),
                    cadence = CAST(:cadence AS text),
                    cadence_count = :cadence_count,
                    response_violation_action = CAST(:response_violation_action AS text),
                    available = COALESCE(CAST(:available AS boolean), available),
                    is_custom = (
                        CAST(:policy AS text) IS DISTINCT FROM default_policy
                        OR CAST(:model AS text) IS DISTINCT FROM default_model
                        OR CAST(:replacement_message AS text) IS DISTINCT FROM default_replacement_message
                        OR CAST(:config AS jsonb) IS DISTINCT FROM default_config
                        OR CAST(:cadence AS text) IS DISTINCT FROM default_cadence
                        OR :cadence_count <> 1
                        OR CAST(:response_violation_action AS text) <> 'correct'
                    ),
                    updated_by_user_id = :updated_by,
                    updated_at = CURRENT_TIMESTAMP
                WHERE slug = :slug AND is_active = true
                RETURNING slug, label, description, stage, execution_mode, evaluator_type, policy, default_policy,
                    replacement_message,
                    default_replacement_message, model, default_model, cadence, cadence_count,
                    response_violation_action, available,
                    allowed_models, config, default_config, is_custom, created_at, updated_at
                """
            ),
            {
                "policy": cleaned_policy,
                "model": cleaned_model,
                "replacement_message": cleaned_replacement_message,
                "config": json.dumps(cleaned_config),
                "cadence": cleaned_cadence,
                "cadence_count": cadence_count,
                "response_violation_action": response_violation_action,
                "available": available,
                "updated_by": updated_by,
                "slug": key,
            },
        )
        row = result.fetchone()
        if row is None:
            raise RuntimeError(f"Guardrail catalog row for {key!r} is missing")
        payload_row = dict(row._mapping)
        await session.commit()

    is_custom = bool(payload_row["is_custom"])
    invalidate_tenant_cache()
    logger.info(
        f"Tenant guardrail setting updated: guardrail_id={key} custom={is_custom} by={updated_by}",
        event="tenant_config.guardrails.updated",
        data={"guardrail_id": key, "is_custom": is_custom, "updated_by": updated_by},
    )
    return _guardrail_setting_with_model_options(_guardrail_setting_payload(payload_row), available_models)


@dataclass(frozen=True, slots=True)
class GuardrailInstanceSettings:
    """The editable settings of one agent-owned guardrail instance."""

    policy: str | None
    replacement_message: str
    model: str | None
    config: dict[str, object]
    cadence: GuardrailCadence
    cadence_count: int | None = None
    response_violation_action: str | None = None


class GuardrailUnavailableError(Exception):
    """The guardrail is unavailable and the agent does not hold it."""


async def assign_agent_guardrail(
    agent_id: str,
    guardrail_id: str,
    *,
    settings: GuardrailInstanceSettings | None,
    updated_by: str,
) -> None:
    """Assign a guardrail to an agent (idempotent), then set the instance ``settings`` when given.

    Assigning a guardrail the agent does not hold snapshots the current catalog row into an agent-owned instance;
    later catalog edits never rewrite it.
    The guardrail must be available unless the agent already holds it, so an existing instance stays editable while
    the guardrail is unavailable. ``settings`` are validated
    (and an LLM evaluator's changed model or policy probed) before anything is written.
    """
    key = guardrail_id
    catalog = await require_guardrail_catalog_row(key)
    definition = _guardrail_definition_for_slug(key)
    db = await get_database()
    current = await db.get_agent_guardrail_instance(agent_id, key)
    if current is None and not catalog["available"]:
        raise GuardrailUnavailableError(f"Guardrail '{key}' is unavailable and cannot be assigned.")

    cleaned: GuardrailInstanceSettings | None = None
    if settings is not None:
        tenant = get_current_tenant()
        if not tenant:
            raise RuntimeError("Tenant ContextVar is not set — cannot update guardrail settings")
        if definition is None or definition.evaluator_type == "llm":
            available_models = await _get_available_guardrail_models(tenant)
            cleaned_policy: str | None = _validate_guardrail_policy(settings.policy)
            cleaned_model: str | None = _validate_guardrail_model(settings.model, available_models)
        else:
            if settings.policy is not None or settings.model is not None:
                raise ValueError("Deterministic guardrails do not accept policy or model")
            cleaned_policy = None
            cleaned_model = None
        snapshot = catalog if current is None else current
        cadence_count = (
            settings.cadence_count if settings.cadence_count is not None else snapshot.get("cadence_count", 1)
        )
        violation_action = (
            settings.response_violation_action
            if settings.response_violation_action is not None
            else snapshot.get("response_violation_action", "correct")
        )
        _validate_guardrail_execution_controls(catalog["stage"], cadence_count, violation_action)
        cleaned = GuardrailInstanceSettings(
            policy=cleaned_policy,
            replacement_message=_validate_guardrail_replacement_message(settings.replacement_message),
            model=cleaned_model,
            config=validate_guardrail_config(definition, settings.config),
            cadence=_validate_guardrail_cadence(settings.cadence),
            cadence_count=cadence_count,
            response_violation_action=violation_action,
        )
        if (
            cleaned_model is not None
            and cleaned_policy is not None
            and (snapshot["model"] != cleaned_model or snapshot["policy"] != cleaned_policy)
        ):
            await probe_guardrail_model(
                guardrail_id=key,
                model=cleaned_model,
                tenant=tenant,
                policy=cleaned_policy,
                **({"custom_stage": catalog["stage"]} if definition is None else {}),
            )

    if not await db.assign_guardrail(agent_id, catalog["id"], assigned_by=updated_by):
        raise GuardrailUnavailableError(f"Guardrail '{key}' is unavailable and cannot be assigned.")
    if cleaned is None:
        return
    updated = await db.update_agent_guardrail_instance(
        agent_id,
        key,
        policy=cleaned.policy,
        model=cleaned.model,
        config=cleaned.config,
        replacement_message=cleaned.replacement_message,
        cadence=cleaned.cadence,
        cadence_count=cast(int, cleaned.cadence_count),
        response_violation_action=cast(str, cleaned.response_violation_action),
        updated_by=updated_by,
    )
    if updated is None:
        raise RuntimeError(f"Guardrail '{key}' instance for agent '{agent_id}' disappeared while updating")
    logger.info(
        f"Agent guardrail instance updated: agent_id={agent_id} guardrail_id={key} by={updated_by}",
        event="agent_config.guardrails.instance_updated",
        data={"agent_id": agent_id, "guardrail_id": key, "updated_by": updated_by},
    )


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
