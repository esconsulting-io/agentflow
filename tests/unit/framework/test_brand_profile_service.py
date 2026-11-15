from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_company_context_cache_key_separates_sibling_runtime_policy_snapshots():
    from framework.prompts.block_registry import prompt_block_registry

    registration = prompt_block_registry.get_block("company_context")
    assert registration is not None
    assert registration.scope_key is not None

    athens = SimpleNamespace(principal_kind="human", token_claims={"policy_snapshot_digest": "athens-policy"})
    tokyo = SimpleNamespace(principal_kind="human", token_claims={"policy_snapshot_digest": "tokyo-policy"})
    with patch("framework.prompts.catalog_block.get_auth_principal", return_value=athens):
        athens_key = registration.scope_key()
    with patch("framework.prompts.catalog_block.get_auth_principal", return_value=tokyo):
        tokyo_key = registration.scope_key()

    assert athens_key != tokyo_key


def test_runtime_brand_profile_overlays_known_fields_without_exposing_unknown_values():
    from framework.services.brand_profile_service import apply_runtime_brand_profile

    principal = SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=({"scopeType": "account", "scopeId": "athens"},),
        runtime_effective_config={
            "branding": {
                "company_name": "Athens Cycle",
                "colors": [{"role": "key", "hex": "#123456"}],
                "asset_storage_secret": "must-not-escape",
            }
        },
    )

    result = apply_runtime_brand_profile(
        {"company_name": "Tenant", "overview": "Tenant overview", "colors": []},
        principal,
    )

    assert result == {
        "company_name": "Athens Cycle",
        "overview": "Tenant overview",
        "colors": [{"role": "key", "hex": "#123456"}],
    }


def test_runtime_brand_profile_is_noop_without_authenticated_scope_path():
    from framework.services.brand_profile_service import apply_runtime_brand_profile

    profile = {"company_name": "Tenant"}
    principal = SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=(),
        runtime_effective_config={"branding": {"company_name": "Scoped"}},
    )

    assert apply_runtime_brand_profile(profile, principal) is profile


def test_runtime_brand_assets_overlay_only_public_asset_urls():
    from framework.services.tenant_config_service import apply_runtime_brand_assets

    principal = SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=({"scopeType": "account", "scopeId": "athens"},),
        runtime_effective_config={
            "branding": {
                "assets": {
                    "website_url": "https://athens.example.com",
                    "logo_url": "https://cdn.example.com/athens-logo.svg",
                    "storage_secret": "must-not-escape",
                }
            }
        },
    )

    result = apply_runtime_brand_assets(
        {
            "website_url": "https://tenant.example.com",
            "favicon_url": "https://tenant.example.com/favicon.ico",
            "logo_url": None,
            "icon_url": None,
        },
        principal,
    )

    assert result == {
        "website_url": "https://athens.example.com",
        "favicon_url": "https://tenant.example.com/favicon.ico",
        "logo_url": "https://cdn.example.com/athens-logo.svg",
        "icon_url": None,
    }


def test_runtime_brand_assets_are_noop_without_authenticated_scope_path():
    from framework.services.tenant_config_service import apply_runtime_brand_assets

    assets = {"logo_url": "https://tenant.example.com/logo.svg"}
    principal = SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=(),
        runtime_effective_config={"branding": {"assets": {"logo_url": "https://account.example.com/logo.svg"}}},
    )

    assert apply_runtime_brand_assets(assets, principal) is assets


@pytest.mark.asyncio
async def test_get_tenant_overview_includes_canonical_website(monkeypatch):
    from framework.services import brand_profile_service, tenant_config_service

    checkouts = []
    queries = []

    class _FakeSession:
        async def __aenter__(self):
            checkouts.append(self)
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, sql, *_args, **_kwargs):
            queries.append(str(sql))
            row = (
                SimpleNamespace(company_name="Acme", overview="Overview")
                if "FROM brand_profile" in str(sql)
                else SimpleNamespace(website_url="https://acme.example", favicon_url=None, logo_url=None, icon_url=None)
            )
            return SimpleNamespace(first=lambda: row)

    fake_db = SimpleNamespace(async_session_factory=lambda: _FakeSession())
    for module in (brand_profile_service, tenant_config_service):
        monkeypatch.setattr(module, "get_database", AsyncMock(return_value=fake_db))

    assert await brand_profile_service.get_tenant_overview() == {
        "company_name": "Acme",
        "website_url": "https://acme.example",
        "overview": "Overview",
    }
    assert len(checkouts) == 1
    assert len(queries) == 2


@pytest.mark.asyncio
async def test_render_and_persist_brand_skill_marks_catalog_row_as_system(monkeypatch):
    from framework.services import brand_profile_service

    class _FakeDb:
        def __init__(self) -> None:
            self.upsert_calls: list[dict[str, object]] = []

        async def upsert_db_skill(self, **kwargs):
            self.upsert_calls.append(kwargs)
            return kwargs

    fake_db = _FakeDb()
    brand_default = SimpleNamespace(
        id="3440bd8f-2ea9-5d71-91cb-25d82dce1e00",
        name="brand",
        description="Brand skill",
        tags=["brand"],
        required_tools=["load_skill"],
        required_artifacts=[],
        required_skills=[],
        frontmatter={"license": "MIT", "metadata": {"author": "example"}},
        is_templated=True,
    )
    invalidate_cache = Mock()

    monkeypatch.setattr(brand_profile_service, "load_skill_defaults", lambda: [brand_default])
    monkeypatch.setattr(brand_profile_service, "get_brand_profile", AsyncMock(return_value={"company_name": "Acme"}))
    monkeypatch.setattr(
        "framework.services.tenant_config_service.get_persisted_brand_assets",
        AsyncMock(return_value={"logo_url": "https://example.com/logo.png"}),
    )
    monkeypatch.setattr(
        brand_profile_service,
        "render_brand_skill",
        lambda _profile, _assets, _default: ("Rendered brand", {"SKILL.md": "Rendered brand"}),
    )
    monkeypatch.setattr(brand_profile_service, "get_database", AsyncMock(return_value=fake_db))
    monkeypatch.setattr(brand_profile_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr("framework.prompts.block_registry.invalidate_tenant_prompt_block_cache", invalidate_cache)

    await brand_profile_service.render_and_persist_brand_skill()

    assert fake_db.upsert_calls == [
        {
            "id": "3440bd8f-2ea9-5d71-91cb-25d82dce1e00",
            "name": "brand",
            "description": "Brand skill",
            "body": "Rendered brand",
            "tags": ["brand"],
            "required_tools": ["load_skill"],
            "required_artifacts": [],
            "required_skills": [],
            "frontmatter": {"license": "MIT", "metadata": {"author": "example"}},
            "files": {"SKILL.md": "Rendered brand"},
            "is_system_skill": True,
        }
    ]
    invalidate_cache.assert_called_once_with("tenant-a")


@pytest.mark.asyncio
async def test_render_and_persist_brand_skill_invalidates_cache_when_render_fails(monkeypatch):
    from framework.services import brand_profile_service

    brand_default = SimpleNamespace(name="brand", is_templated=True)
    invalidate_cache = Mock()
    render_error = RuntimeError("render failed")

    monkeypatch.setattr(brand_profile_service, "load_skill_defaults", lambda: [brand_default])
    monkeypatch.setattr(brand_profile_service, "get_brand_profile", AsyncMock(side_effect=render_error))
    monkeypatch.setattr(brand_profile_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr("framework.prompts.block_registry.invalidate_tenant_prompt_block_cache", invalidate_cache)

    with pytest.raises(RuntimeError, match="render failed"):
        await brand_profile_service.render_and_persist_brand_skill()

    invalidate_cache.assert_called_once_with("tenant-a")
