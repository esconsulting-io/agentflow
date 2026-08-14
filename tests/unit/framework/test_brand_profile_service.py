from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.asyncio
async def test_get_tenant_overview_includes_canonical_website(monkeypatch):
    from framework.services import brand_profile_service

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, *_args, **_kwargs):
            return SimpleNamespace(first=lambda: SimpleNamespace(company_name="Acme", overview="Overview"))

    fake_db = SimpleNamespace(async_session_factory=lambda: _FakeSession())
    monkeypatch.setattr(brand_profile_service, "get_database", AsyncMock(return_value=fake_db))
    monkeypatch.setattr(
        "framework.services.tenant_config_service.get_brand_assets",
        AsyncMock(return_value={"website_url": "https://acme.example"}),
    )

    assert await brand_profile_service.get_tenant_overview() == {
        "company_name": "Acme",
        "website_url": "https://acme.example",
        "overview": "Overview",
    }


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
        is_templated=True,
    )
    invalidate_cache = Mock()

    monkeypatch.setattr(brand_profile_service, "load_skill_defaults", lambda: [brand_default])
    monkeypatch.setattr(brand_profile_service, "get_brand_profile", AsyncMock(return_value={"company_name": "Acme"}))
    monkeypatch.setattr(
        "framework.services.tenant_config_service.get_brand_assets",
        AsyncMock(return_value={"logo_url": "https://example.com/logo.png"}),
    )
    monkeypatch.setattr(
        brand_profile_service,
        "render_brand_skill",
        lambda _profile, _assets, _default: ("Rendered brand", {"SKILL.md": "Rendered brand"}),
    )
    monkeypatch.setattr(brand_profile_service, "get_database", AsyncMock(return_value=fake_db))
    monkeypatch.setattr(brand_profile_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(brand_profile_service, "invalidate_tenant_prompt_block_cache", invalidate_cache)

    await brand_profile_service.render_and_persist_brand_skill()

    assert fake_db.upsert_calls == [
        {
            "id": "3440bd8f-2ea9-5d71-91cb-25d82dce1e00",
            "name": "brand",
            "description": "Brand skill",
            "body": "Rendered brand",
            "tags": ["brand"],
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
    monkeypatch.setattr(brand_profile_service, "invalidate_tenant_prompt_block_cache", invalidate_cache)

    with pytest.raises(RuntimeError, match="render failed"):
        await brand_profile_service.render_and_persist_brand_skill()

    invalidate_cache.assert_called_once_with("tenant-a")
