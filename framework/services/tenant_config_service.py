"""Tenant-scoped configuration accessors.

The ``tenant_config`` table holds a single row per tenant DB with settings
that apply to the whole tenant — ``monthly_budget_usd`` (per-tenant LLM spend
cap that overrides :data:`config.settings.LLM_BUDGET_PER_TENANT`), LLM
``service_tier``, plus four brand-asset URLs (``website_url``, ``favicon_url``,
``logo_url``, ``icon_url``) consumed by the ``brand`` skill renderer and the
``customer_website`` KB template binding, plus fixed prompt guardrail
instructions.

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

import json
import time

from sqlalchemy import text as sa_text

from config.settings import DEFAULT_GUARDRAIL_LLM_MODEL
from framework.database.connection import get_current_tenant, get_database
from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    GUARDRAIL_ALLOWED_MODELS,
    GUARDRAIL_IDS,
    GUARDRAIL_POLICY_MAX_LENGTH,
    GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from framework.guardrails.model_probe import probe_guardrail_model
from framework.guardrails.policy_loader import load_guardrail_policy_file
from framework.guardrails.types import GuardrailRuntimeSettings
from framework.llm.model_registry import normalize_supported_model_id
from framework.llm.service_tier import ServiceTier, validate_service_tier
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.brand_value_utils import has_brand_value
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
_service_tier_cache: dict[str, tuple[ServiceTier | None, float]] = {}


_GUARDRAIL_DEFINITIONS = {
    PII_GUARDRAIL_ID: {
        "label": "PII detection",
        "description": "Flags personally identifiable, confidential, or sensitive information in user prompts.",
        "default_model": DEFAULT_GUARDRAIL_LLM_MODEL,
        "default_policy": (
            "Flag the prompt if it contains personally identifiable information, confidential information, "
            "or sensitive information that should not be sent to an agent. Examples include government IDs, "
            "account numbers, authentication secrets, API keys, passwords, private customer data, private "
            "health records, private financial records, and sensitive internal business information. Do not "
            "flag ordinary names, company names, business emails, or business contact details when they are "
            "clearly needed for the user's task. Return state=1 only for high-confidence violations and "
            "state=-1 when sensitive data may be present but blocking is not warranted."
        ),
        "default_replacement_message": (
            "This response was blocked because the request appears to contain personally identifiable, "
            "confidential, or sensitive information. Please remove that information and try again."
        ),
        "default_enabled": True,
    },
    ADHERENCE_GUARDRAIL_ID: {
        "label": "Adherence detection",
        "description": "Flags prompts that are clearly unrelated to the workspace or the agent's task.",
        "default_model": DEFAULT_GUARDRAIL_LLM_MODEL,
        "default_policy": (
            "Flag the prompt if it is clearly unrelated to the workspace's intended business task, redirects "
            "the agent away from its configured purpose, or asks for unrelated general content. Allow greetings, "
            "clarifying questions, setup or context sharing, and reasonable follow-up questions. Return state=1 "
            "only when the prompt is clearly unrelated or off-task and state=-1 for borderline off-topic cases."
        ),
        "default_replacement_message": (
            "This response was blocked because the request appears unrelated to this workspace or agent task. "
            "Please revise your request and try again."
        ),
        "default_enabled": True,
    },
    ROOST_OPEN_SAFETY_GUARDRAIL_ID: {
        "label": "ROOST Open Safety",
        "description": "OpenAI gpt-oss-safeguard customer-service safety policy for broad trust and safety coverage.",
        "default_model": "openrouter/openai/gpt-oss-safeguard-20b",
        "default_policy": load_guardrail_policy_file("roost_open_safety"),
        "default_replacement_message": (
            "This response was blocked because the request appears to violate workspace safety policies. "
            "Please revise your request and try again."
        ),
        "default_enabled": True,
    },
}


def _validate_agent_display_name_key(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("agent_name must be a non-empty string")
    if value != value.strip():
        raise ValueError("agent_name cannot include leading or trailing whitespace")
    return value


def _validate_guardrail_id(value: object) -> str:
    if not isinstance(value, str) or value not in GUARDRAIL_IDS:
        raise ValueError(f"Unsupported guardrail id: {value!r}")
    return value


def _validate_guardrail_policy(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("policy must be a string")
    if not value.strip():
        raise ValueError("policy cannot be empty")
    if len(value) > GUARDRAIL_POLICY_MAX_LENGTH:
        raise ValueError(f"policy cannot exceed {GUARDRAIL_POLICY_MAX_LENGTH} characters")
    return value


def _validate_guardrail_model(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("model must be a string")
    if not value:
        raise ValueError("model must be a non-empty string")
    if value != value.strip():
        raise ValueError("model cannot include leading or trailing whitespace")
    canonical = normalize_supported_model_id(value)
    if canonical not in GUARDRAIL_ALLOWED_MODELS:
        allowed = ", ".join(sorted(GUARDRAIL_ALLOWED_MODELS))
        raise ValueError(f"model must be one of: {allowed}")
    return canonical


def _validate_guardrail_replacement_message(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("replacement_message must be a string")
    if not value.strip():
        raise ValueError("replacement_message cannot be empty")
    if len(value) > GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH:
        raise ValueError(f"replacement_message cannot exceed {GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH} characters")
    return value


def _validate_guardrail_enabled(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("enabled must be a boolean")
    return value


def _validate_guardrail_overrides(raw: object) -> dict[str, dict[str, str | bool]]:
    if not isinstance(raw, dict):
        raise ValueError("tenant_config.guardrails must be a JSON object")

    overrides: dict[str, dict[str, str | bool]] = {}
    for guardrail_id, payload in raw.items():
        key = _validate_guardrail_id(guardrail_id)
        if not isinstance(payload, dict):
            raise ValueError(f"tenant_config.guardrails.{key} must be a JSON object")
        unknown = set(payload) - {"policy", "replacement_message", "model", "enabled"}
        if unknown:
            raise ValueError(f"Unknown tenant_config.guardrails.{key} fields: {sorted(unknown)}")
        missing = {"policy", "replacement_message", "model", "enabled"} - set(payload)
        if missing:
            raise ValueError(f"Missing tenant_config.guardrails.{key} fields: {sorted(missing)}")
        overrides[key] = {
            "policy": _validate_guardrail_policy(payload["policy"]),
            "replacement_message": _validate_guardrail_replacement_message(payload["replacement_message"]),
            "model": _validate_guardrail_model(payload["model"]),
            "enabled": _validate_guardrail_enabled(payload["enabled"]),
        }
    return overrides


def _effective_guardrail_runtime_settings(
    guardrail_id: str,
    overrides: dict[str, dict[str, str | bool]],
) -> GuardrailRuntimeSettings:
    definition = _GUARDRAIL_DEFINITIONS[guardrail_id]
    override = overrides.get(guardrail_id)
    return {
        "policy": str(override["policy"]) if override else definition["default_policy"],
        "replacement_message": (
            str(override["replacement_message"]) if override else definition["default_replacement_message"]
        ),
        "model": str(override["model"]) if override else definition["default_model"],
    }


def _effective_guardrail_enabled(
    guardrail_id: str,
    overrides: dict[str, dict[str, str | bool]],
) -> bool:
    definition = _GUARDRAIL_DEFINITIONS[guardrail_id]
    override = overrides.get(guardrail_id)
    return bool(override["enabled"]) if override else bool(definition["default_enabled"])


def _guardrail_setting_payload(
    guardrail_id: str,
    overrides: dict[str, dict[str, str | bool]],
) -> dict[str, str | bool | list[str]]:
    definition = _GUARDRAIL_DEFINITIONS[guardrail_id]
    effective = _effective_guardrail_runtime_settings(guardrail_id, overrides)
    override = overrides.get(guardrail_id)
    enabled = _effective_guardrail_enabled(guardrail_id, overrides)
    return {
        "id": guardrail_id,
        "label": definition["label"],
        "description": definition["description"],
        "policy": effective["policy"],
        "default_policy": definition["default_policy"],
        "replacement_message": effective["replacement_message"],
        "default_replacement_message": definition["default_replacement_message"],
        "model": effective["model"],
        "default_model": definition["default_model"],
        "enabled": enabled,
        "default_enabled": definition["default_enabled"],
        "allowed_models": sorted(GUARDRAIL_ALLOWED_MODELS),
        "is_custom": override is not None,
    }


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


def _service_tier_cache_get(tenant: str) -> tuple[bool, ServiceTier | None]:
    entry = _service_tier_cache.get(tenant)
    if entry is None:
        return False, None
    value, expires_at = entry
    if time.monotonic() >= expires_at:
        _service_tier_cache.pop(tenant, None)
        return False, None
    return True, value


def _service_tier_cache_put(tenant: str, value: ServiceTier | None) -> None:
    _service_tier_cache[tenant] = (value, time.monotonic() + _CACHE_TTL_SECONDS)


def invalidate_tenant_cache(tenant: str | None = None) -> None:
    """Drop the cached entry for ``tenant`` (or the current-context tenant).

    Called after writes so the next read hits the DB and sees the new
    value, rather than waiting for the TTL to expire.
    """
    if tenant is None:
        tenant = get_current_tenant()
    if tenant:
        _cache.pop(tenant, None)
        _service_tier_cache.pop(tenant, None)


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


async def get_tenant_service_tier() -> ServiceTier | None:
    """Return the tenant service-tier override, or ``None`` when unset."""
    tenant = _cache_key()
    hit, cached = _service_tier_cache_get(tenant)
    if hit:
        return cached

    db = await get_database()
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa_text("SELECT service_tier FROM tenant_config WHERE id = CAST(:id AS UUID)"),
            {"id": _SINGLETON_ID},
        )
        result = row.first()
    value = validate_service_tier(result[0]) if result is not None else None
    _service_tier_cache_put(tenant, value)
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

    current_assets = await get_brand_assets()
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


async def get_agent_display_name_overrides() -> dict[str, str]:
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
    async with db.async_session_factory() as session:
        result = await session.execute(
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


async def get_guardrail_overrides() -> dict[str, dict[str, str | bool]]:
    """Return stored guardrail overrides keyed by fixed guardrail id."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text("SELECT guardrails FROM tenant_config WHERE id = CAST(:id AS UUID)"),
            {"id": _SINGLETON_ID},
        )
        row = result.first()
    if row is None:
        raise RuntimeError("tenant_config singleton row is missing")
    return _validate_guardrail_overrides(row[0])


async def get_guardrail_settings() -> list[dict[str, str | bool | list[str]]]:
    """Return the effective tenant guardrail settings in stable display order."""
    overrides = await get_guardrail_overrides()
    return [_guardrail_setting_payload(guardrail_id, overrides) for guardrail_id in GUARDRAIL_IDS]


async def get_guardrail_runtime_settings(guardrail_ids: tuple[str, ...]) -> dict[str, GuardrailRuntimeSettings]:
    """Return effective runtime settings for the requested fixed guardrails."""
    overrides = await get_guardrail_overrides()
    settings: dict[str, GuardrailRuntimeSettings] = {}
    for guardrail_id in guardrail_ids:
        key = _validate_guardrail_id(guardrail_id)
        if _effective_guardrail_enabled(key, overrides):
            settings[key] = _effective_guardrail_runtime_settings(key, overrides)
    return settings


async def set_guardrail_setting(
    guardrail_id: str,
    *,
    policy: str,
    replacement_message: str,
    model: str,
    enabled: bool,
    updated_by: str,
) -> dict[str, str | bool | list[str]]:
    """Set one guardrail setting and return the effective setting."""
    key = _validate_guardrail_id(guardrail_id)
    definition = _GUARDRAIL_DEFINITIONS[key]
    cleaned_policy = _validate_guardrail_policy(policy)
    cleaned_replacement_message = _validate_guardrail_replacement_message(replacement_message)
    cleaned_model = _validate_guardrail_model(model)
    cleaned_enabled = _validate_guardrail_enabled(enabled)
    tenant = get_current_tenant()
    if not tenant:
        raise RuntimeError("Tenant ContextVar is not set — cannot update guardrail settings")
    await probe_guardrail_model(model=cleaned_model, tenant=tenant, policy=cleaned_policy)
    is_custom = (
        cleaned_policy != definition["default_policy"]
        or cleaned_replacement_message != definition["default_replacement_message"]
        or cleaned_model != definition["default_model"]
        or cleaned_enabled != definition["default_enabled"]
    )
    custom_payload = (
        {
            "policy": cleaned_policy,
            "replacement_message": cleaned_replacement_message,
            "model": cleaned_model,
            "enabled": cleaned_enabled,
        }
        if is_custom
        else {}
    )

    db = await get_database()
    if not custom_payload:
        stmt = sa_text(
            """
            UPDATE tenant_config
            SET
                guardrails = tenant_config.guardrails - CAST(:guardrail_id AS text),
                updated_by_user_id = :updated_by,
                updated_at = NOW()
            WHERE id = CAST(:id AS UUID)
            """
        )
        params = {"id": _SINGLETON_ID, "guardrail_id": key, "updated_by": updated_by}
    else:
        stmt = sa_text(
            """
            UPDATE tenant_config
            SET
                guardrails = tenant_config.guardrails || jsonb_build_object(
                    CAST(:guardrail_id AS text),
                    CAST(:payload AS jsonb)
                ),
                updated_by_user_id = :updated_by,
                updated_at = NOW()
            WHERE id = CAST(:id AS UUID)
            """
        )
        params = {
            "id": _SINGLETON_ID,
            "guardrail_id": key,
            "payload": json.dumps(custom_payload),
            "updated_by": updated_by,
        }
    async with db.async_session_factory() as session:
        result = await session.execute(stmt, params)
        if result.rowcount != 1:
            raise RuntimeError("tenant_config singleton row is missing")
        await session.commit()

    invalidate_tenant_cache()
    logger.info(
        f"Tenant guardrail setting updated: guardrail_id={key} custom={bool(custom_payload)} by={updated_by}",
        event="tenant_config.guardrails.updated",
        data={"guardrail_id": key, "is_custom": bool(custom_payload), "updated_by": updated_by},
    )
    overrides = await get_guardrail_overrides()
    return _guardrail_setting_payload(key, overrides)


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
