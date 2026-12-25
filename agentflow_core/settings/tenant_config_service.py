"""Tenant-scoped model settings, web search configuration and display names."""

from __future__ import annotations

import json
from typing import cast

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.audit.catalog_audit_service import record_catalog_mutation
from agentflow_core.database.connection import (
    get_current_tenant,
    get_database,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.service_tier import ServiceTier, validate_service_tier
from agentflow_core.models.stored_settings import StoredSettings
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.web_search import validate_web_search_provider
from agentflow_core.settings.tenant_config_store import (
    get_agent_display_name_overrides,
)
from agentflow_core.settings.tenant_web_search import (
    _CACHE_MAX_ENTRIES,
    _CACHE_TTL_SECONDS,
    _SINGLETON_ID,
    _cache_key,
    _web_search_provider_cache,
)
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.local_ttl_cache import MISSING, TtlLruCache
from agentflow_core.utils.settings_merge import merge_settings_objects
from agentflow_core.utils.validation import is_unpadded_str

logger = get_logger()


async def update_tenant_chat_settings(
    settings: JsonObject, *, updated_by: str, replace: bool = False, session: AsyncSession | None = None
) -> JsonObject:
    """Serialize shared PATCH/reset operations on the existing tenant singleton."""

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
            else merge_settings_objects(StoredSettings.model_validate(existing).to_update_dict(), settings)
        )
        validated = StoredSettings.model_validate(merged).to_update_dict()
        await session.execute(
            sa_text(
                "UPDATE tenant_config SET chat_settings = CAST(:settings AS JSONB), "
                "updated_by_user_id = :updated_by, updated_at = NOW() WHERE id = CAST(:id AS UUID)"
            ),
            {"id": _SINGLETON_ID, "settings": json.dumps(validated), "updated_by": updated_by},
        )
    return validated


# Both caches are keyed by tenant name, and a single process can be routed
# traffic for any tenant in the installation, so the key space is only as
# bounded as the customer list. An unbounded map here retains one entry per
# tenant ever seen for the life of the worker. The bound makes the worst case
# a DB round trip for the least-recently-used tenant instead of unbounded
# growth; ``None`` is a cached answer in both ("no override configured"), so
# reads test the ``MISSING`` sentinel rather than truthiness.

_service_tier_cache: TtlLruCache[str, ServiceTier | None] = TtlLruCache(
    max_entries=_CACHE_MAX_ENTRIES, ttl_seconds=_CACHE_TTL_SECONDS
)


def _validate_agent_display_name_key(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("agent_name must be a non-empty string")
    if not is_unpadded_str(value):
        raise ValueError("agent_name cannot include leading or trailing whitespace")
    return value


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
