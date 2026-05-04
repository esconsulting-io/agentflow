"""Render the per-tenant ``brand`` skill from ``.j2`` templates.

The framework ships ``skills/brand/SKILL.md.j2`` plus ``references/*.md.j2``
support files. ``load_skill_defaults()`` reads them as raw template text and
flags the SkillDefault with ``is_templated=True``. This module renders those
templates against the tenant's structured ``brand_profile`` row and the
``tenant_config`` brand-asset URLs, producing concrete markdown that gets
upserted into ``skills.body`` + ``skill_files`` like any static skill.

Rendering uses Jinja2's ``SandboxedEnvironment`` because the templates ship
in operator-controlled code, not user content — the sandbox is belt-and-suspenders
in case a future template includes user-provided fragments.
"""

from __future__ import annotations

from typing import Any

from jinja2 import Environment
from jinja2.sandbox import SandboxedEnvironment

from framework.skills.defaults import SkillDefault

_env: Environment | None = None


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
    from jinja2.runtime import Undefined

    if isinstance(value, Undefined) or value is None:
        return default_value
    if boolean and not value:
        return default_value
    return value


def _get_env() -> Environment:
    global _env
    if _env is None:
        _env = SandboxedEnvironment(
            autoescape=False,  # Templates emit markdown, not HTML — no escaping.
            trim_blocks=True,
            lstrip_blocks=True,
            keep_trailing_newline=True,
        )
        # Override the built-in ``default`` filter so it also treats
        # ``None`` as missing (see _default_filter).
        _env.filters["default"] = _default_filter
        _env.filters["d"] = _default_filter
    return _env


def render_brand_skill(
    profile: dict[str, Any],
    assets: dict[str, Any] | None,
    default: SkillDefault,
) -> tuple[str, dict[str, str]]:
    """Render a templated brand skill's body and files.

    Both inputs are plain dicts: ``profile`` is the singleton ``brand_profile``
    row from :func:`framework.services.brand_profile_service.get_brand_profile`
    and ``assets`` is the tenant_config brand-asset URLs from
    :func:`framework.services.tenant_config_service.get_brand_assets`. Jinja
    resolves ``profile.field`` against dict keys, so no coercion is needed.

    Returns ``(rendered_body, {path: rendered_content, ...})`` ready for
    ``db.upsert_db_skill``.
    """
    env = _get_env()
    context = {"profile": profile or {}, "assets": assets or {}}

    rendered_body = env.from_string(default.body).render(**context)
    rendered_files = {path: env.from_string(content).render(**context) for path, content in default.files.items()}
    return rendered_body, rendered_files
