"""Integration tests for the brand profile + tenant brand-asset endpoints.

Exercises:

- Singleton ``brand_profile`` GET/PUT/reset round-trips and the resulting
  re-render of the templated ``brand`` skill body + reference files.
- Partial ``PUT /tenant/brand-assets`` honouring omitted keys.
- SSRF guard on ``PUT /tenant/brand-assets`` (loopback rejected).
- ``GET`` / ``PUT /tenant/web-search-provider`` round-trips, clearing, and rejection of unknown providers.
- ``PATCH`` / ``DELETE /skills/{brand skill id}`` returning 409
  ``skill_not_editable`` — the templated brand skill is read-only via skill CRUD.
- ``POST /brand-profile/regenerate`` blocks until the LLM returns and
  overwrites the profile with the new suggestion (HTTP + LLM stubbed).
Runs against a real tenant Postgres (``DATABASE_URL`` required). The LLM
suggestion and outbound HTTP fetch are stubbed at the module boundary.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from framework.database.connection import get_database, set_current_tenant
from framework.integrations import web_search as web_search_selection
from framework.services.brand_profile_service import _SINGLETON_ID as PROFILE_SINGLETON
from framework.services.tenant_config_service import (
    _SINGLETON_ID as CONFIG_SINGLETON,
    invalidate_tenant_cache,
)
from framework.services.website_to_brand import (
    BrandAssetSuggestion,
    BrandLinkSuggestion,
    BrandSuggestion,
    ColorRoleSuggestion,
    DesignTokensSuggestion,
    WebsiteSuggestion,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "contoso")


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _reset_brand_state():
    """Clear brand_profile and tenant_config asset columns between tests."""
    await _wipe_state()
    invalidate_tenant_cache(TENANT)
    yield
    await _wipe_state()
    invalidate_tenant_cache(TENANT)


async def _wipe_state() -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE brand_profile SET "
                "company_name = NULL, overview = NULL, "
                "colors = '[]'::jsonb, color_blends = '[]'::jsonb, "
                "color_usage_rules = '[]'::jsonb, typography = '[]'::jsonb, "
                "hierarchy = '[]'::jsonb, social_links = '[]'::jsonb, "
                "company_links = '[]'::jsonb, hero_image_url = NULL, "
                'design_tokens = \'{"radius_px":[],"spacing_px":[],"shadow_tokens":[]}\'::jsonb, '
                "updated_by_user_id = NULL "
                "WHERE id = CAST(:id AS UUID)"
            ),
            {"id": PROFILE_SINGLETON},
        )
        await session.execute(
            sa.text(
                "UPDATE tenant_config SET "
                "website_url = NULL, favicon_url = NULL, logo_url = NULL, icon_url = NULL, "
                "web_search_provider = NULL "
                "WHERE id = CAST(:id AS UUID)"
            ),
            {"id": CONFIG_SINGLETON},
        )
        await session.commit()


@pytest.fixture
def admin_client():
    # Exercise the existing development-only admin bypass.
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        email="admin@example.com",
        tenant_name=TENANT,
        principal_type="user",
        token_scopes=[],
    )
    app.dependency_overrides[get_current_user] = lambda: principal
    app.dependency_overrides[get_current_principal] = lambda: principal
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_current_principal, None)


# ---------------------------------------------------------------------------
# brand_profile GET / PUT / reset
# ---------------------------------------------------------------------------


async def test_get_returns_empty_singleton(admin_client):
    async with admin_client as client:
        resp = await client.get("/api/v1/brand-profile")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["company_name"] is None
    assert body["overview"] is None
    assert body["colors"] == []
    assert body["color_blends"] == []
    assert body["color_usage_rules"] == []
    assert body["typography"] == []
    assert body["hierarchy"] == []
    assert body["social_links"] == []
    assert body["company_links"] == []
    assert body["hero_image_url"] is None
    assert body["design_tokens"] == {"radius_px": [], "spacing_px": [], "shadow_tokens": []}


async def test_put_partial_update_persists_and_renders(admin_client):
    payload = {
        "company_name": "Acme Corp",
        "overview": "Acme builds delightful things for delighted humans.",
        "colors": [
            {"role": "key", "name": "Brand Green", "hex": "#81FBA5", "description": None},
        ],
        "color_usage_rules": ["Use brand key as the dominant accent (60%)."],
        "company_links": [{"label": "Docs", "url": "https://acme.example/docs"}],
    }
    async with admin_client as client:
        put_resp = await client.put("/api/v1/brand-profile", json=payload)
    assert put_resp.status_code == 200, put_resp.text
    body = put_resp.json()
    assert body["company_name"] == "Acme Corp"
    assert body["overview"] == "Acme builds delightful things for delighted humans."
    assert body["colors"] == [
        {"role": "key", "name": "Brand Green", "hex": "#81FBA5", "description": None},
    ]
    assert body["color_usage_rules"] == ["Use brand key as the dominant accent (60%)."]
    # Untouched fields should still be empty.
    assert body["color_blends"] == []
    assert body["typography"] == []
    assert body["hierarchy"] == []
    assert body["social_links"] == []
    assert body["company_links"] == [{"label": "Docs", "url": "https://acme.example/docs"}]
    assert body["hero_image_url"] is None
    assert body["design_tokens"] == {"radius_px": [], "spacing_px": [], "shadow_tokens": []}

    db = await get_database()
    async with db.async_session_factory() as session:
        row = await session.execute(sa.text("SELECT id, body FROM skills WHERE name = 'brand' AND is_active = true"))
        skill_row = row.first()
        file_rows = []
        if skill_row is not None:
            rendered = await session.execute(
                sa.text("SELECT path, content FROM skill_files WHERE skill_id = CAST(:skill_id AS UUID) ORDER BY path"),
                {"skill_id": str(skill_row[0])},
            )
            file_rows = rendered.all()
    assert skill_row is not None, "brand skill row missing after profile update"
    assert "Brand Asset Creation" in skill_row[1], "Rendered body should keep the base brand skill"
    rendered_files = dict(file_rows)
    # Name, website, and overview reach the agent via the company_context
    # prompt block; the skill must not repeat them when loaded.
    assert "Acme Corp" not in skill_row[1]
    assert "references/company-context.md" in rendered_files
    assert "https://acme.example/docs" in rendered_files["references/company-context.md"]
    assert "Acme Corp" not in rendered_files["references/company-context.md"]
    assert "Acme builds delightful" not in rendered_files["references/company-context.md"]
    assert "references/visual-identity.md" in rendered_files
    assert "#81FBA5" in rendered_files["references/visual-identity.md"]


async def test_reset_clears_profile(admin_client):
    async with admin_client as client:
        await client.put("/api/v1/brand-profile", json={"company_name": "Acme"})
        reset_resp = await client.post("/api/v1/brand-profile/reset")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["company_name"] is None


async def test_unknown_brand_profile_field_rejected(admin_client):
    async with admin_client as client:
        resp = await client.put("/api/v1/brand-profile", json={"tagline": "We make things"})
    assert resp.status_code == 422


async def test_put_rejects_non_http_web_signal_urls(admin_client):
    async with admin_client as client:
        resp = await client.put(
            "/api/v1/brand-profile",
            json={"social_links": [{"label": "Bad", "url": "javascript:alert(1)"}]},
        )
    assert resp.status_code == 422


async def test_put_rejects_out_of_range_design_tokens(admin_client):
    async with admin_client as client:
        resp = await client.put(
            "/api/v1/brand-profile",
            json={"design_tokens": {"radius_px": [-1], "spacing_px": [999], "shadow_tokens": ["x"]}},
        )
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# tenant brand-assets
# ---------------------------------------------------------------------------


async def test_brand_assets_partial_update(admin_client):
    async with admin_client as client:
        # Set logo only, website stays NULL.
        resp = await client.put(
            "/api/v1/tenant/brand-assets",
            json={"logo_url": "https://example.com/logo.png"},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["logo_url"] == "https://example.com/logo.png"
    assert body["website_url"] is None
    assert body["favicon_url"] is None
    assert body["icon_url"] is None


async def test_brand_assets_reject_loopback(admin_client):
    async with admin_client as client:
        resp = await client.put(
            "/api/v1/tenant/brand-assets",
            json={"website_url": "http://127.0.0.1/"},
        )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# tenant web-search-provider
# ---------------------------------------------------------------------------


_NO_PROVIDER = (
    "No web search provider key is configured for this tenant - an admin can add one in Integrations settings."
)
_PARALLEL_UNCONFIGURED = (
    "Parallel is this tenant's selected web search provider but has no key - an admin can add its key in "
    "Integrations settings."
)


@pytest.fixture
def platform_web_search_keys(monkeypatch):
    """Configure exactly the given web search providers through platform environment keys, with no default."""
    monkeypatch.setattr(web_search_selection, "WEB_SEARCH_PROVIDER", None)

    def configure(*providers: str) -> None:
        for provider, env_var in (
            ("perplexity", "PERPLEXITY_API_KEY"),
            ("exa", "EXA_API_KEY"),
            ("parallel", "PARALLEL_API_KEY"),
        ):
            if provider in providers:
                monkeypatch.setenv(env_var, f"{provider}-platform-key")
            else:
                monkeypatch.delenv(env_var, raising=False)

    return configure


def _web_search_setting(stored, resolved, error):
    return {"web_search_provider": stored, "resolved_web_search_provider": resolved, "resolution_error": error}


async def test_web_search_provider_selection_round_trips_and_reports_the_resolved_provider(
    admin_client, platform_web_search_keys
):
    platform_web_search_keys("exa")
    async with admin_client as client:
        unset = await client.get("/api/v1/tenant/web-search-provider")
        selected = await client.put("/api/v1/tenant/web-search-provider", json={"web_search_provider": "parallel"})
        stored = await client.get("/api/v1/tenant/web-search-provider")
        reselected = await client.put("/api/v1/tenant/web-search-provider", json={"web_search_provider": "exa"})
        cleared = await client.put("/api/v1/tenant/web-search-provider", json={"web_search_provider": ""})

    responses = (unset, selected, stored, reselected, cleared)
    assert [response.status_code for response in responses] == [200] * 5
    assert [response.json() for response in responses] == [
        _web_search_setting(None, "exa", None),
        _web_search_setting("parallel", None, _PARALLEL_UNCONFIGURED),
        _web_search_setting("parallel", None, _PARALLEL_UNCONFIGURED),
        _web_search_setting("exa", "exa", None),
        _web_search_setting(None, "exa", None),
    ]


@pytest.mark.parametrize(
    ("providers", "default", "expected"),
    [
        ((), None, _web_search_setting(None, None, _NO_PROVIDER)),
        (
            ("perplexity", "parallel"),
            None,
            _web_search_setting(
                None,
                None,
                "This deployment supplies keys for several web search providers (Perplexity, Parallel) - an admin "
                "must choose the tenant's web search provider, or the operator must set WEB_SEARCH_PROVIDER.",
            ),
        ),
        (("perplexity", "parallel"), "parallel", _web_search_setting(None, "parallel", None)),
        (
            ("perplexity",),
            "exa",
            _web_search_setting(
                None,
                None,
                "Exa is this deployment's default web search provider but the deployment has no key for it - an "
                "admin can add its key in Integrations settings.",
            ),
        ),
    ],
)
async def test_web_search_provider_get_reports_the_platform_resolution(
    admin_client, platform_web_search_keys, monkeypatch, providers, default, expected
):
    platform_web_search_keys(*providers)
    monkeypatch.setattr(web_search_selection, "WEB_SEARCH_PROVIDER", default)
    async with admin_client as client:
        response = await client.get("/api/v1/tenant/web-search-provider")

    assert (response.status_code, response.json()) == (200, expected)


@pytest.mark.parametrize("body", [{"web_search_provider": "bing"}, {"web_search_provider": "Exa"}, {"provider": "exa"}])
async def test_web_search_provider_rejects_unknown_values(admin_client, platform_web_search_keys, body):
    platform_web_search_keys()
    async with admin_client as client:
        rejected = await client.put("/api/v1/tenant/web-search-provider", json=body)
        stored = await client.get("/api/v1/tenant/web-search-provider")

    assert rejected.status_code == 422
    assert stored.json() == _web_search_setting(None, None, _NO_PROVIDER)


# ---------------------------------------------------------------------------
# brand skill CRUD guards
# ---------------------------------------------------------------------------


async def _brand_skill_id(client) -> str:
    listed = await client.get("/api/v1/skills", params={"name": "brand", "include_unavailable": "true"})
    assert listed.status_code == 200, listed.text
    [brand] = listed.json()
    assert brand["managed"] is True
    return brand["id"]


async def test_direct_brand_skill_patch_returns_409(admin_client):
    async with admin_client as client:
        resp = await client.patch(
            f"/api/v1/skills/{await _brand_skill_id(client)}",
            json={"description": "Trying to bypass the brand profile"},
        )
    assert (resp.status_code, resp.json()["code"]) == (409, "skill_not_editable")


async def test_direct_brand_skill_delete_returns_409(admin_client):
    async with admin_client as client:
        resp = await client.delete(f"/api/v1/skills/{await _brand_skill_id(client)}")
    assert (resp.status_code, resp.json()["code"]) == (409, "skill_not_editable")


# ---------------------------------------------------------------------------
# regenerate (LLM + HTTP stubbed)
# ---------------------------------------------------------------------------


async def test_regenerate_requires_website_url(admin_client):
    """No website_url set → 409 Conflict."""
    async with admin_client as client:
        resp = await client.post("/api/v1/brand-profile/regenerate")
    assert resp.status_code == 409


async def test_regenerate_overwrites_profile(admin_client):
    """Regenerate persists the LLM suggestion and re-renders the skill."""
    suggestion = WebsiteSuggestion(
        profile=BrandSuggestion(
            company_name="Acme",
            overview="Acme builds delightful things for delighted humans.",
            colors=[ColorRoleSuggestion(role="key", name="Brand Blue", hex="#1F2AFF")],
            social_links=[BrandLinkSuggestion(label="LinkedIn", url="https://linkedin.com/company/acme")],
            company_links=[BrandLinkSuggestion(label="About", url="https://example.com/about")],
            hero_image_url="https://example.com/hero.png",
            design_tokens=DesignTokensSuggestion(radius_px=[8], spacing_px=[16], shadow_tokens=[]),
        ),
        assets=BrandAssetSuggestion(
            favicon_url="https://example.com/favicon.ico",
            logo_url="https://example.com/logo.png",
            icon_url=None,
        ),
        source_url="https://example.com/",
    )
    async with admin_client as client:
        await client.put(
            "/api/v1/tenant/brand-assets",
            json={"website_url": "https://example.com/"},
        )
        # Patch the *source* module — ``brand_profile_service`` imports
        # ``suggest_brand_profile_from_url`` lazily inside
        # ``regenerate_brand_profile_from_website``, so the symbol never
        # binds onto the service module's namespace. Patching there would
        # raise AttributeError before the test even ran.
        with patch(
            "framework.services.website_to_brand.suggest_brand_profile_from_url",
            new=AsyncMock(return_value=suggestion),
        ):
            resp = await client.post("/api/v1/brand-profile/regenerate")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["company_name"] == "Acme"
    assert body["overview"].startswith("Acme builds delightful")
    assert body["colors"] == [
        {"role": "key", "name": "Brand Blue", "hex": "#1F2AFF", "description": None},
    ]
    assert body["social_links"] == [{"label": "LinkedIn", "url": "https://linkedin.com/company/acme"}]
    assert body["company_links"] == [{"label": "About", "url": "https://example.com/about"}]
    assert body["hero_image_url"] == "https://example.com/hero.png"
    assert body["design_tokens"] == {"radius_px": [8], "spacing_px": [16], "shadow_tokens": []}

    db = await get_database()
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa.text("SELECT company_name FROM brand_profile WHERE id = CAST(:id AS UUID)"),
            {"id": PROFILE_SINGLETON},
        )
    assert row.scalar() == "Acme", "Regenerate must persist the LLM suggestion"
