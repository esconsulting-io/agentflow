"""Regression tests for ``render_brand_skill``.

The renderer is a thin wrapper around a SandboxedEnvironment with a
``finalize`` callback that turns ``None`` into ``""``. Without it,
Jinja's ``| default(...)`` filter doesn't fire on ``None`` values
(only on ``Undefined``), and unset brand-profile fields render as the
literal string ``"None"`` instead of the template fallback.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.services.brand_template_renderer import render_brand_skill

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _default(body: str, files: dict[str, str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(body=body, files=files or {})


def test_default_filter_substitutes_for_none_profile_field() -> None:
    template = '{{ profile.company_name | default("Your Company") }}'
    body, _files = render_brand_skill({"company_name": None}, {}, _default(template))
    assert body == "Your Company"


def test_default_filter_substitutes_for_none_asset_field() -> None:
    template = '{{ assets.favicon_url | default("/favicon.ico") }}'
    body, _files = render_brand_skill({}, {"favicon_url": None}, _default(template))
    assert body == "/favicon.ico"


def test_present_value_overrides_default() -> None:
    template = '{{ profile.overview | default("Fallback") }}'
    body, _files = render_brand_skill({"overview": "We make widgets"}, {}, _default(template))
    assert body == "We make widgets"


def test_files_render_with_same_finalize_behavior() -> None:
    files = {
        "references/visual.md": '# {{ profile.brand_name | default("Acme") }}',
    }
    _body, rendered = render_brand_skill({"brand_name": None}, {}, _default("", files))
    assert rendered["references/visual.md"] == "# Acme"


def test_undefined_attribute_also_uses_default() -> None:
    # Belt-and-suspenders: even if a future schema drops a field entirely
    # (so Jinja sees ``Undefined``, not ``None``), the filter still fires.
    template = '{{ profile.nonexistent | default("Fallback") }}'
    body, _files = render_brand_skill({}, {}, _default(template))
    assert body == "Fallback"
