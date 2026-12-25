"""Render the per-tenant ``brand`` skill from ``.j2`` templates.

The framework ships ``skills/brand/SKILL.md.j2`` plus ``references/*.md.j2``
support files. ``load_skill_defaults()`` reads them as raw template text and
flags the SkillDefault with ``is_templated=True``. This module renders those
templates against the tenant's structured ``brand_profile`` row and the
``tenant_config`` brand-asset URLs, producing concrete markdown that gets
upserted into ``skills.body`` + ``skill_files`` like any static skill.

The top-level skill is always rendered. Support files are rendered only when
there is tenant-specific data for them, which keeps the default Brand skill
useful without filling the catalog with empty placeholder references.

Rendering uses Jinja2's ``SandboxedEnvironment`` because the templates ship
in operator-controlled code, not user content — the sandbox is belt-and-suspenders
in case a future template includes user-provided fragments.
"""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from jinja2 import Environment
from jinja2.runtime import Undefined
from jinja2.sandbox import SandboxedEnvironment

from agentflow_core.brand_values import has_brand_value
from agentflow_core.skills.defaults import SkillDefault

# Company name, website, and overview reach the agent through the
# ``company_context`` prompt block, so they never gate or fill this reference.
_COMPANY_REFERENCE_PROFILE_FIELDS = ("social_links", "company_links", "hero_image_url")
_VISUAL_REFERENCE_PROFILE_FIELDS = (
    "colors",
    "color_blends",
    "color_usage_rules",
    "typography",
    "hierarchy",
    "design_tokens",
)
_VISUAL_REFERENCE_ASSET_FIELDS = ("logo_url", "icon_url", "favicon_url")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MARKDOWN_INLINE_ESCAPE_RE = re.compile(r"([\\`*_{}\[\]<>|])")


def _default_filter(value: Any, default_value: str = "", boolean: bool = False) -> Any:
    """Drop-in replacement for Jinja's built-in ``default`` filter that also
    treats Python ``None`` as missing.

    ``get_brand_profile()`` returns ``None`` for unset columns, but Jinja's
    stock ``default`` filter only fires for ``Undefined`` (not ``None``)
    when ``boolean=False``. Templates would otherwise render the literal
    string ``"None"`` for every unset field. We intercept ``None`` before
    delegating to the standard semantics so existing
    ``{{ profile.x | default("Y") }}`` calls just work.
    """
    if isinstance(value, Undefined) or value is None:
        return default_value
    if boolean and not value:
        return default_value
    return value


def _plain_text(value: Any) -> str:
    if isinstance(value, Undefined) or value is None:
        return ""
    return _CONTROL_CHARS_RE.sub("", str(value))


def _brand_inline_filter(value: Any) -> str:
    """Render tenant/website-derived text as inert inline markdown data."""
    text = re.sub(r"\s+", " ", _plain_text(value)).strip()
    return _MARKDOWN_INLINE_ESCAPE_RE.sub(r"\\\1", text)


def _brand_block_filter(value: Any) -> str:
    """Render tenant/website-derived prose as quoted data, not instructions."""
    text = _plain_text(value).strip()
    if not text:
        return ""
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def _build_env() -> Environment:
    env = SandboxedEnvironment(
        autoescape=False,  # Templates emit markdown, not HTML — no escaping.
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    # Override the built-in ``default`` filter so it also treats
    # ``None`` as missing (see _default_filter).
    env.filters["default"] = _default_filter
    env.filters["d"] = _default_filter
    env.filters["brand_inline"] = _brand_inline_filter
    env.filters["brand_block"] = _brand_block_filter
    return env


# Built once at import; the environment is never mutated after this.
_env = _build_env()


def _get_env() -> Environment:
    return _env


def _has_any(fields: tuple[str, ...], values: Mapping[str, object]) -> bool:
    return any(has_brand_value(values.get(field)) for field in fields)


def _has_company_reference_data(profile: Mapping[str, object]) -> bool:
    return _has_any(_COMPANY_REFERENCE_PROFILE_FIELDS, profile)


def _has_visual_reference_data(profile: Mapping[str, object], assets: dict[str, Any]) -> bool:
    return _has_any(_VISUAL_REFERENCE_PROFILE_FIELDS, profile) or _has_any(_VISUAL_REFERENCE_ASSET_FIELDS, assets)


def _should_render_file(path: str, profile: Mapping[str, object], assets: dict[str, Any]) -> bool:
    normalized = path.replace("\\", "/")
    if normalized == "references/company-context.md":
        return _has_company_reference_data(profile)
    if normalized == "references/visual-identity.md":
        return _has_visual_reference_data(profile, assets)
    return _has_company_reference_data(profile) or _has_visual_reference_data(profile, assets)


def render_brand_reference(
    path: str, profile: Mapping[str, object], assets: dict[str, Any], default: SkillDefault
) -> str | None:
    template = default.files.get(path)
    if template is None or not _should_render_file(path, profile, assets):
        return None
    return _get_env().from_string(template).render(profile=profile, assets=assets)


def render_brand_skill(
    profile: Mapping[str, object],
    assets: dict[str, Any] | None,
    default: SkillDefault,
) -> tuple[str, dict[str, str]]:
    """Render a templated brand skill's body and files.

    Both inputs are plain dicts: ``profile`` is the singleton ``brand_profile``
    row from :func:`framework.first_party.brand.brand_profile_service.get_brand_profile`
    and ``assets`` is the tenant_config brand-asset URLs from
    :func:`framework.settings.tenant_config_store.get_brand_assets`. Jinja
    resolves ``profile.field`` against dict keys, so no coercion is needed.

    Returns ``(rendered_body, {path: rendered_content, ...})`` ready for
    ``ContentCatalogStore(db).upsert_db_skill``.
    """
    rendered_body = _get_env().from_string(default.body).render(profile=profile, assets=assets or {})
    rendered_files = {}
    for path in default.files:
        content = render_brand_reference(path, profile, assets or {}, default)
        if content is not None:
            rendered_files[path] = content
    return rendered_body, rendered_files
