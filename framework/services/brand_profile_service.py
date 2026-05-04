"""Tenant brand profile accessors.

The ``brand_profile`` table holds the structured fields that drive the
templated ``brand`` skill (company name, voice, colors, fonts, do/don't
rules). It's a singleton per tenant DB — exactly one row, fixed UUID,
seeded by migration 0055. Updates re-render the brand skill body + its
reference files immediately so the next agent prompt sees the new content.

This module is the sole writer to ``brand_profile`` and the canonical
read path. Callers reach the brand skill rendering through
:func:`render_and_persist_brand_skill` rather than poking the skill
table directly so the body never drifts from the structured profile.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text as sa_text

from framework.database.connection import get_current_tenant, get_database
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.services.brand_template_renderer import render_brand_skill
from framework.skills.defaults import load_skill_defaults

logger = get_logger()

# Fixed UUID for the brand_profile singleton row, seeded in migration
# 0054_add_brand_profile_and_tenant_assets.
_SINGLETON_ID = "00000000-0000-0000-0000-000000000002"

# All editable fields on brand_profile. Used by update + reset to enumerate
# columns and by GET to project a stable shape regardless of NULL columns.
_PROFILE_FIELDS = (
    "company_name",
    "tagline",
    "mission",
    "industry",
    "boilerplate",
    "voice_descriptors",
    "style_guide_base",
    "use_contractions",
    "use_oxford_comma",
    "pronoun_default",
    "pronoun_custom",
    "heading_case",
    "critical_donts",
    "primary_colors",
    "accent_colors",
    "heading_font",
    "label_font",
    "photography_style",
)

_JSONB_FIELDS = {"voice_descriptors", "critical_donts", "primary_colors", "accent_colors"}


def _row_to_profile(row: Any) -> dict[str, Any]:
    """Project a SELECT * row into a stable BrandProfile dict shape.

    JSONB columns come back as Python lists; scalar columns may be None.
    """
    return {field: getattr(row, field) for field in _PROFILE_FIELDS}


async def get_brand_profile() -> dict[str, Any]:
    """Return the singleton brand profile for the current tenant DB.

    Always returns a dict with every field populated (NULL for unset
    scalars, ``[]`` for unset arrays). The migration seeds the row at
    creation time so the singleton always exists.
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text(
                "SELECT "
                + ", ".join(_PROFILE_FIELDS)
                + ", updated_by_user_id, updated_at "
                + "FROM brand_profile WHERE id = CAST(:id AS UUID)"
            ),
            {"id": _SINGLETON_ID},
        )
        row = result.first()
    if row is None:
        # Should be impossible — migration seeds the singleton — but stay
        # defensive: return an empty profile rather than 500ing on a
        # tenant whose migration somehow skipped the seed.
        logger.warning(
            "brand_profile singleton missing; returning empty profile",
            event="brand_profile.singleton.missing",
            data={"id": _SINGLETON_ID},
        )
        return {field: ([] if field in _JSONB_FIELDS else None) for field in _PROFILE_FIELDS} | {
            "updated_by_user_id": None,
            "updated_at": None,
        }

    profile = _row_to_profile(row)
    profile["updated_by_user_id"] = row.updated_by_user_id
    profile["updated_at"] = row.updated_at
    return profile


async def update_brand_profile(
    fields: dict[str, Any],
    *,
    updated_by: str | None,
    _render: bool = True,
) -> dict[str, Any]:
    """Partial update of the brand profile.

    Only keys present in ``fields`` are written; omitted fields stay as-is.
    Re-renders the brand skill body + reference files after commit so the
    next agent prompt reflects the new profile.

    ``_render`` is an internal escape hatch for the autofill background
    task: when both ``update_brand_profile`` and ``update_brand_assets``
    fire back-to-back, the caller renders once at the end instead of
    paying for two full template runs + skill upserts.
    """
    unknown = set(fields) - set(_PROFILE_FIELDS)
    if unknown:
        raise ValueError(f"Unknown brand_profile fields: {sorted(unknown)}")

    if not fields:
        # No-op write: skip the render + cache invalidation. Empty PUTs
        # arrive when the client serialises a partial with all fields
        # omitted; treating them as no-ops avoids gratuitous prompt-block
        # cache busts.
        return await get_brand_profile()

    set_clauses: list[str] = []
    params: dict[str, Any] = {"id": _SINGLETON_ID, "updated_by": updated_by}
    for column, value in fields.items():
        bind = f"v_{column}"
        if column in _JSONB_FIELDS:
            set_clauses.append(f"{column} = CAST(:{bind} AS JSONB)")
            params[bind] = json.dumps(value if value is not None else [])
        else:
            set_clauses.append(f"{column} = :{bind}")
            params[bind] = value
    set_clauses.append("updated_by_user_id = :updated_by")
    set_clauses.append("updated_at = NOW()")

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa_text(f"UPDATE brand_profile SET {', '.join(set_clauses)} WHERE id = CAST(:id AS UUID)"),
            params,
        )
        await session.commit()

    if _render:
        await render_and_persist_brand_skill()
    logger.info(
        f"Brand profile updated: fields={sorted(fields)} by={updated_by}",
        event="brand_profile.updated",
        data={"fields": sorted(fields), "updated_by": updated_by},
    )
    return await get_brand_profile()


async def reset_brand_profile(*, updated_by: str | None) -> dict[str, Any]:
    """Clear every editable column to NULL / empty array, then re-render.

    Restores the placeholder body and the template-default reference
    files. Tenant-level brand-asset URLs in ``tenant_config`` are NOT
    touched — they're a separate concern owned by ``tenant_config_service``.
    """
    set_clauses: list[str] = []
    for column in _PROFILE_FIELDS:
        if column in _JSONB_FIELDS:
            set_clauses.append(f"{column} = '[]'::jsonb")
        else:
            set_clauses.append(f"{column} = NULL")
    set_clauses.append("updated_by_user_id = :updated_by")
    set_clauses.append("updated_at = NOW()")

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa_text(f"UPDATE brand_profile SET {', '.join(set_clauses)} WHERE id = CAST(:id AS UUID)"),
            {"id": _SINGLETON_ID, "updated_by": updated_by},
        )
        await session.commit()

    await render_and_persist_brand_skill()
    logger.info(
        f"Brand profile reset by={updated_by}",
        event="brand_profile.reset",
        data={"updated_by": updated_by},
    )
    return await get_brand_profile()


async def render_and_persist_brand_skill() -> None:
    """Render ``skills/brand/`` against the current profile + assets and upsert.

    Used after profile / asset writes. The bootstrap path renders inside
    ``_sync_resource_catalog`` directly because it's already iterating
    over every SkillDefault — calling this from there would double the
    DB round-trip without changing behaviour.
    """
    from framework.services.tenant_config_service import get_brand_assets

    brand_default = next((d for d in load_skill_defaults() if d.name == "brand"), None)
    if brand_default is None or not brand_default.is_templated:
        # No brand skill template (e.g. dev environment with skills/brand/
        # removed). Silently skip — non-fatal.
        return

    profile = await get_brand_profile()
    assets = await get_brand_assets()

    body, files = render_brand_skill(profile, assets, brand_default)

    db = await get_database()
    await db.upsert_db_skill(
        id=brand_default.id,
        name=brand_default.name,
        description=brand_default.description,
        body=body,
        # Forward ``tags`` so a profile / asset write doesn't clear the
        # tag list seeded by ``_sync_resource_catalog`` at bootstrap.
        tags=brand_default.tags,
        files=files,
    )

    tenant = get_current_tenant()
    if tenant:
        invalidate_tenant_prompt_block_cache(tenant)
