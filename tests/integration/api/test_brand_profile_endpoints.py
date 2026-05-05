"""Integration tests for the brand profile + tenant brand-asset endpoints.

Exercises:

- Singleton ``brand_profile`` GET/PUT/reset round-trips and the resulting
  re-render of the templated ``brand`` skill body + reference files.
- Partial ``PUT /tenant/brand-assets`` honouring omitted keys.
- SSRF guard on ``PUT /tenant/brand-assets`` (loopback rejected).
- ``DELETE /skills/brand`` and ``PUT /skills/brand`` returning 409 — the
  templated brand skill is read-only via the skill CRUD path.
- ``POST /brand-profile/regenerate`` blocks until the LLM returns and
  overwrites the profile with the new suggestion (HTTP + LLM stubbed).
- KB binding: customer_website KB syncs once ``tenant_config.website_url``
  is set, returns None until then.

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
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.database.connection import get_database, set_current_tenant
from framework.knowledge.kb_templates import load_system_kb_template_kwargs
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

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "syncly")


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
                "website_url = NULL, favicon_url = NULL, logo_url = NULL, icon_url = NULL "
                "WHERE id = CAST(:id AS UUID)"
            ),
            {"id": CONFIG_SINGLETON},
        )
        await session.commit()


@pytest.fixture
def admin_client():
    # ``dev|local-dev-user`` short-circuits ``require_tenant_admin_principal``
    # to admin without hitting the Syncly Core API. CI doesn't run Core, so a
    # real lookup would fail closed and break every admin-gated assertion.
    app.dependency_overrides[get_current_user] = lambda: Auth0User(
        auth0_user_id="dev|local-dev-user",
        email="admin@example.com",
        tenant_name=TENANT,
        principal_type="user",
        token_scopes=[],
        raw_token=None,
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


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
    assert body["company_links"] == []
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
    assert "references/company-context.md" in rendered_files
    assert "Acme Corp" in rendered_files["references/company-context.md"]
    assert "Acme builds delightful" in rendered_files["references/company-context.md"]
    assert "references/visual-identity.md" in rendered_files
    assert "#81FBA5" in rendered_files["references/visual-identity.md"]


async def test_reset_clears_profile(admin_client):
    async with admin_client as client:
        await client.put("/api/v1/brand-profile", json={"company_name": "Acme"})
        reset_resp = await client.post("/api/v1/brand-profile/reset")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["company_name"] is None


async def test_unknown_field_silently_dropped(admin_client):
    """Pydantic ignores extras by default; the dropped legacy fields don't 422."""
    async with admin_client as client:
        resp = await client.put("/api/v1/brand-profile", json={"tagline": "We make things"})
    assert resp.status_code == 200, resp.text
    # Legacy ``tagline`` no longer exists on the schema and should not appear in the response.
    assert "tagline" not in resp.json()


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
# brand skill CRUD guards
# ---------------------------------------------------------------------------


async def test_direct_brand_skill_put_returns_409(admin_client):
    async with admin_client as client:
        resp = await client.put(
            "/api/v1/skills/brand",
            json={"description": "Trying to bypass the brand profile"},
        )
    assert resp.status_code == 409


async def test_direct_brand_skill_delete_returns_409(admin_client):
    async with admin_client as client:
        resp = await client.delete("/api/v1/skills/brand")
    assert resp.status_code == 409


# ---------------------------------------------------------------------------
# KB binding resolution
# ---------------------------------------------------------------------------


async def test_kb_binding_unresolved_skips_template():
    """customer_website KB should not appear in seed kwargs when website_url is NULL."""
    kwargs = await load_system_kb_template_kwargs(TENANT)
    keys = [k.get("name") for k in kwargs]
    assert "Customer Website" not in keys


async def test_kb_binding_resolves_when_website_url_set(admin_client):
    async with admin_client as client:
        await client.put(
            "/api/v1/tenant/brand-assets",
            json={"website_url": "https://example.com/"},
        )
    kwargs = await load_system_kb_template_kwargs(TENANT)
    matched = [k for k in kwargs if k.get("name") == "Customer Website"]
    assert matched, "customer_website KB should sync once website_url is set"
    config = matched[0]
    assert config.get("source_paths") == ["https://example.com/"]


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
