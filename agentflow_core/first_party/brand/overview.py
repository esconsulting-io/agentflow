"""Read the effective company overview for prompt rendering."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from sqlalchemy import text as sa_text

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.connection import get_database
from agentflow_core.execution.scoped_runtime import has_runtime_scope_context, runtime_configuration_document
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.settings.tenant_config_store import (
    apply_runtime_brand_assets,
)
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.prompt_read_budget import prompt_database_read

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


_SINGLETON_ID = "00000000-0000-0000-0000-000000000002"


BRAND_PROFILE_FIELDS = (
    "company_name",
    "overview",
    "colors",
    "color_blends",
    "color_usage_rules",
    "typography",
    "hierarchy",
    "social_links",
    "company_links",
    "hero_image_url",
    "design_tokens",
)


def apply_runtime_brand_profile(profile: JsonObject, principal: AuthenticatedPrincipal | None) -> JsonObject:
    """Overlay display-safe scoped brand fields for the authenticated runtime session.

    The result is open: the runtime host owns the overlaid values, which are not re-validated here.
    """
    if not has_runtime_scope_context(principal):
        return profile
    effective_config = principal.runtime_effective_config
    if not isinstance(effective_config, dict):
        return profile
    branding = effective_config.get("branding") or effective_config.get("brandProfile")
    if not isinstance(branding, dict):
        settings = effective_config.get("settings")
        branding = settings.get("branding") if isinstance(settings, dict) else None
    if not isinstance(branding, dict):
        branding = {}
    decision_document = runtime_configuration_document(principal, resource_type="branding")
    if decision_document is not None:
        branding = decision_document
    if not branding:
        return profile
    allowed = set(BRAND_PROFILE_FIELDS)
    overlay = {key: value for key, value in branding.items() if key in allowed}
    return {**profile, **json.loads(json.dumps(overlay))}


async def get_tenant_overview(*, session: AsyncSession | None = None) -> dict[str, str | None]:
    """Return the tenant's company name, website, and overview.

    Narrow projection of the ``brand_profile`` singleton for callers
    (e.g. the ``company_context`` prompt block) that only need the
    company context strings, not the full brand structure (colors,
    typography, hierarchy). The website is owned by ``tenant_config`` and
    shares the same joined snapshot and canonical runtime overlay.
    """
    db = await get_database()
    async with prompt_database_read(db), session_scope(db, session) as read_session:
        row = (
            await read_session.execute(
                sa_text(
                    "SELECT p.company_name,p.overview,c.website_url FROM (VALUES(1)) AS anchor(n) "
                    "LEFT JOIN brand_profile p ON p.id=CAST(:profile_id AS UUID) "
                    "LEFT JOIN tenant_config c ON c.id='00000000-0000-0000-0000-000000000001'::uuid"
                ),
                {"profile_id": _SINGLETON_ID},
            )
        ).one()
    principal = get_auth_principal()
    website = apply_runtime_brand_assets({"website_url": row.website_url}, principal)["website_url"]
    effective = apply_runtime_brand_profile(
        {"company_name": row.company_name, "website_url": website, "overview": row.overview}, principal
    )
    return {key: effective[key] for key in ("company_name", "website_url", "overview")}
