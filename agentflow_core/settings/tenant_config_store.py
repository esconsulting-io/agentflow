"""Tenant display name and brand asset reads from the ``tenant_config`` singleton.

Brand rendering and settings share these reads without loading the asset writer.
"""

from __future__ import annotations

import json

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.connection import get_database
from agentflow_core.execution.scoped_runtime import has_runtime_scope_context, runtime_configuration_document
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.json_types import JsonObject

# Fixed UUID for the singleton ``tenant_config`` row — seeded in migration
# 0030_tenant_config so every tenant DB starts with exactly one row.
TENANT_CONFIG_ID = "00000000-0000-0000-0000-000000000001"

BRAND_ASSET_FIELDS = ("website_url", "favicon_url", "logo_url", "icon_url")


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
            {"id": TENANT_CONFIG_ID},
        )
        row = result.first()
    if row is None or row[0] is None:
        return {}
    raw = row[0]
    if not isinstance(raw, dict):
        return {}
    return {k: v.strip() for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v.strip()}


def apply_runtime_brand_assets(
    assets: dict[str, str | None], principal: AuthenticatedPrincipal | None
) -> dict[str, str | None]:
    """Overlay public brand asset URLs from the authenticated scope snapshot."""
    if not has_runtime_scope_context(principal):
        return assets
    effective_config = principal.runtime_effective_config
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
    allowed = set(BRAND_ASSET_FIELDS)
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
            {"id": TENANT_CONFIG_ID},
        )
        row = result.first()
    assets: dict[str, str | None] = (
        dict.fromkeys(BRAND_ASSET_FIELDS)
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


async def get_tenant_chat_settings(*, session: AsyncSession | None = None) -> JsonObject:
    """Read shared preferences without creating state or caching across workers."""
    db = await get_database()
    async with session_scope(db, session) as scoped:
        return (
            await scoped.execute(
                sa_text("SELECT chat_settings FROM tenant_config WHERE id = CAST(:id AS UUID)"),
                {"id": TENANT_CONFIG_ID},
            )
        ).scalar_one()
