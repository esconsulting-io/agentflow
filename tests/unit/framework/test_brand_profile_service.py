from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from tests.utils.principal_fakes import principal_namespace


def test_company_context_cache_key_separates_sibling_runtime_policy_snapshots():
    from agentflow_core.prompts.block_registry import prompt_block_registry

    registration = prompt_block_registry.get_block("company_context")
    assert registration is not None
    assert registration.scope_key is not None

    from tests.fixtures.principals import authenticated_principal_fixture

    athens = authenticated_principal_fixture(
        user_id="athens", tenant_name="test", token_claims={"policy_snapshot_digest": "athens-policy"}
    )
    tokyo = authenticated_principal_fixture(
        user_id="tokyo", tenant_name="test", token_claims={"policy_snapshot_digest": "tokyo-policy"}
    )
    with patch("agentflow_core.prompts.catalog_block.get_auth_principal", return_value=athens):
        athens_key = registration.scope_key()
    with patch("agentflow_core.prompts.catalog_block.get_auth_principal", return_value=tokyo):
        tokyo_key = registration.scope_key()

    assert athens_key != tokyo_key


def test_runtime_brand_profile_overlays_known_fields_without_exposing_unknown_values():
    from agentflow_core.first_party.brand.overview import apply_runtime_brand_profile

    principal = principal_namespace(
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
    from agentflow_core.first_party.brand.overview import apply_runtime_brand_profile

    profile = {"company_name": "Tenant"}
    principal = principal_namespace(
        runtime_provider="external",
        runtime_scope_path=(),
        runtime_effective_config={"branding": {"company_name": "Scoped"}},
    )

    assert apply_runtime_brand_profile(profile, principal) is profile


def test_runtime_brand_assets_overlay_only_public_asset_urls():
    from agentflow_core.settings.tenant_config_store import apply_runtime_brand_assets

    principal = principal_namespace(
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
    from agentflow_core.settings.tenant_config_store import apply_runtime_brand_assets

    assets = {"logo_url": "https://tenant.example.com/logo.svg"}
    principal = principal_namespace(
        runtime_provider="external",
        runtime_scope_path=(),
        runtime_effective_config={"branding": {"assets": {"logo_url": "https://account.example.com/logo.svg"}}},
    )

    assert apply_runtime_brand_assets(assets, principal) is assets


async def test_render_and_persist_brand_skill_marks_catalog_row_as_system(monkeypatch):
    from agentflow_core.first_party.brand import brand_profile_service

    class _FakeDb:
        def __init__(self) -> None:
            self.upsert_calls: list[dict[str, object]] = []

        async def upsert_db_skill(self, **kwargs):
            self.upsert_calls.append(kwargs)
            return kwargs

    fake_db = _FakeDb()
    monkeypatch.setattr(brand_profile_service, "ContentCatalogStore", lambda owner: owner)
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
    monkeypatch.setattr(
        brand_profile_service, "get_persisted_brand_profile", AsyncMock(return_value={"company_name": "Acme"})
    )
    monkeypatch.setattr(
        "agentflow_core.first_party.brand.brand_profile_service.get_persisted_brand_assets",
        AsyncMock(return_value={"logo_url": "https://example.com/logo.png"}),
    )
    monkeypatch.setattr(
        brand_profile_service,
        "render_brand_skill",
        lambda _profile, _assets, _default: ("Rendered brand", {"SKILL.md": "Rendered brand"}),
    )
    monkeypatch.setattr(brand_profile_service, "get_database", AsyncMock(return_value=fake_db))
    monkeypatch.setattr(brand_profile_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(
        "agentflow_core.first_party.brand.brand_profile_service.invalidate_tenant_prompt_block_cache", invalidate_cache
    )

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


async def test_render_and_persist_brand_skill_invalidates_cache_when_render_fails(monkeypatch):
    from agentflow_core.first_party.brand import brand_profile_service

    brand_default = SimpleNamespace(name="brand", is_templated=True)
    invalidate_cache = Mock()
    render_error = RuntimeError("render failed")

    monkeypatch.setattr(brand_profile_service, "load_skill_defaults", lambda: [brand_default])
    monkeypatch.setattr(brand_profile_service, "get_persisted_brand_profile", AsyncMock(side_effect=render_error))
    monkeypatch.setattr(brand_profile_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(
        "agentflow_core.first_party.brand.brand_profile_service.invalidate_tenant_prompt_block_cache", invalidate_cache
    )

    with pytest.raises(RuntimeError, match="render failed"):
        await brand_profile_service.render_and_persist_brand_skill()

    invalidate_cache.assert_called_once_with("tenant-a")


async def test_disabled_brand_skips_managed_guidance_and_queued_autofill(monkeypatch):
    from agentflow_core.config import settings
    from agentflow_core.first_party.brand import assets, brand_profile_service as profile

    monkeypatch.setattr(settings.settings, "AGENTFLOW_FIRST_PARTY_MODULES", ())
    monkeypatch.setattr(settings.settings, "AGENTFLOW_EXTENSION_MODULES", ())
    with patch.object(profile, "get_database", new_callable=AsyncMock) as database:
        assert await profile.get_artifact_brand_guidance() == ""
        await assets._maybe_kick_off_brand_autofill(tenant="absent", website_url="https://example.com", updated_by=None)
        await assets._run_brand_autofill("absent", "https://example.com", None)
    database.assert_not_awaited()


async def test_enabled_missing_brand_extra_refuses_manual_write_before_database(monkeypatch):
    from agentflow_core.first_party import brand
    from agentflow_core.first_party.brand import assets, brand_profile_service as profile

    monkeypatch.setattr(brand, "find_spec", lambda _name: None)
    with patch.object(profile, "get_database", new_callable=AsyncMock) as database:
        with pytest.raises(brand.BrandUnavailableError, match=r"Core \[brand\] extra"):
            await profile.update_brand_profile({"company_name": "No write"}, updated_by=None)
        with pytest.raises(brand.BrandUnavailableError, match=r"Core \[brand\] extra"):
            await assets.update_brand_assets({"website_url": "https://example.com"}, updated_by=None)
    database.assert_not_awaited()


def test_static_brand_override_is_not_managed_but_template_requires_brand(monkeypatch):
    from dataclasses import replace

    from agentflow_core.config import settings
    from agentflow_core.first_party.brand import BrandUnavailableError, brand_profile_service as profile

    template = next(default for default in profile.load_skill_defaults() if default.name == "brand")
    monkeypatch.setattr(settings.settings, "AGENTFLOW_FIRST_PARTY_MODULES", ())
    monkeypatch.setattr(settings.settings, "AGENTFLOW_EXTENSION_MODULES", ())
    monkeypatch.setattr(profile, "load_skill_defaults", lambda: [replace(template, is_templated=False)])
    profile.validate_brand_rendering()
    assert not profile.is_managed_brand_skill("brand", is_system_skill=True)
    monkeypatch.setattr(profile, "load_skill_defaults", lambda: [template])
    with pytest.raises(BrandUnavailableError, match="Templated skills require"):
        profile.validate_brand_rendering()
