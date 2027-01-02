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

import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_database
from agentflow_core.first_party.brand.overview import _SINGLETON_ID as PROFILE_SINGLETON
from agentflow_core.first_party.brand.website import (
    BrandAssetSuggestion,
    BrandLinkSuggestion,
    BrandSuggestion,
    ColorRoleSuggestion,
    DesignTokensSuggestion,
    WebsiteSuggestion,
)
from agentflow_core.integrations import web_search as web_search_selection
from agentflow_core.security import url_safety
from agentflow_core.settings.tenant_config_service import invalidate_tenant_cache
from agentflow_core.settings.tenant_web_search import _SINGLETON_ID as CONFIG_SINGLETON
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.workspace_keys import converge_platform_keys
from tests.utils.principal_fakes import principal_namespace

pytestmark = [
    pytest.mark.integration,
]

TENANT = os.getenv("TENANT", "contoso")


@pytest.fixture(autouse=True)
async def _reset_brand_state(requires_database):
    """Clear brand_profile and tenant_config asset columns between tests."""
    await _wipe_state()
    invalidate_tenant_cache(TENANT)
    yield
    await _wipe_state()
    invalidate_tenant_cache(TENANT)


@pytest.fixture
def public_website(monkeypatch):
    """Every website host resolves to a public address, so saving a URL needs no DNS server."""
    monkeypatch.setattr(url_safety, "resolve_public_addresses", AsyncMock(return_value=("93.184.216.34",)))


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


# ---------------------------------------------------------------------------
# brand_profile GET / PUT / reset
# ---------------------------------------------------------------------------


async def test_get_returns_empty_singleton(admin_client):
    async with admin_client as client:
        resp = await client.get("/api/v1/brand-profile")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["autofill_available"] is True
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
        row = await session.execute(sa.text("SELECT id, body FROM skills WHERE name = 'brand' AND archived_at IS NULL"))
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


async def test_scoped_brand_is_visible_to_the_session_and_excluded_from_the_saved_skill(admin_client, monkeypatch):

    from agentflow_core.first_party.brand import brand_profile_service

    scope = principal_namespace(
        runtime_provider="external",
        runtime_scope_path=({"scopeType": "account", "scopeId": "studio"},),
        runtime_effective_config={
            "branding": {"company_links": [{"label": "Studio only", "url": "https://studio.example/"}]}
        },
    )
    monkeypatch.setattr(brand_profile_service, "get_auth_principal", lambda: scope)
    async with admin_client as client:
        response = await client.put(
            "/api/v1/brand-profile", json={"company_links": [{"label": "Tenant", "url": "https://tenant.example/"}]}
        )
    assert response.status_code == 200
    assert response.json()["company_links"][0]["url"] == "https://studio.example/"
    db = await get_database()
    async with db.async_session_factory() as session:
        reference = await session.scalar(
            sa.text("""
            SELECT f.content FROM skill_files f JOIN skills s ON s.id=f.skill_id
            WHERE s.name='brand' AND s.archived_at IS NULL AND f.path='references/company-context.md'
        """)
        )
    assert "https://tenant.example/" in reference
    assert "studio.example" not in reference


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


async def test_brand_assets_partial_update(admin_client, public_website):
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
    """Configure exactly the given web search providers through platform environment keys, with no default, and
    converge the tenant's platform-key connections as tenant bootstrap does."""
    monkeypatch.setattr(web_search_selection, "WEB_SEARCH_PROVIDER", None)

    async def configure(*providers: str) -> None:
        for provider, env_var in (
            ("perplexity", "PERPLEXITY_API_KEY"),
            ("exa", "EXA_API_KEY"),
            ("parallel", "PARALLEL_API_KEY"),
        ):
            if provider in providers:
                monkeypatch.setenv(env_var, f"{provider}-platform-key")
            else:
                monkeypatch.delenv(env_var, raising=False)
        await converge_platform_keys(TENANT)

    return configure


def _web_search_setting(stored, resolved, error):
    return {"web_search_provider": stored, "resolved_web_search_provider": resolved, "resolution_error": error}


async def test_web_search_provider_selection_round_trips_and_reports_the_resolved_provider(
    admin_client, platform_web_search_keys
):
    await platform_web_search_keys("exa")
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
    await platform_web_search_keys(*providers)
    monkeypatch.setattr(web_search_selection, "WEB_SEARCH_PROVIDER", default)
    async with admin_client as client:
        response = await client.get("/api/v1/tenant/web-search-provider")

    assert (response.status_code, response.json()) == (200, expected)


@pytest.mark.parametrize("body", [{"web_search_provider": "bing"}, {"web_search_provider": "Exa"}, {"provider": "exa"}])
async def test_web_search_provider_rejects_unknown_values(admin_client, platform_web_search_keys, body):
    await platform_web_search_keys()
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


async def test_regenerate_overwrites_profile(admin_client, public_website):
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
    # Saving a website starts a background scan of it, which fills the empty profile first.
    autofill = AsyncMock(
        return_value=WebsiteSuggestion(
            profile=BrandSuggestion(company_name="Scanned", overview="Scanned when the website was saved."),
            assets=BrandAssetSuggestion(),
            source_url="https://example.com/",
        )
    )
    async with admin_client as client:
        with patch("agentflow_core.first_party.brand.assets.suggest_brand_profile_from_url", new=autofill):
            saved = await client.put("/api/v1/tenant/brand-assets", json={"website_url": "https://example.com/"})
            await drain_background_tasks()
        assert saved.status_code == 200, saved.text
        autofill.assert_awaited_once_with("https://example.com/")
        assert (await client.get("/api/v1/brand-profile")).json()["company_name"] == "Scanned"
        with patch(
            "agentflow_core.first_party.brand.brand_profile_service.suggest_brand_profile_from_url",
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
    assert body["design_tokens"] == {
        "radius_px": [8],
        "spacing_px": [16],
        "shadow_tokens": [],
        "website_samples": [],
        "website_images": [],
    }

    db = await get_database()
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa.text("SELECT company_name FROM brand_profile WHERE id = CAST(:id AS UUID)"),
            {"id": PROFILE_SINGLETON},
        )
    assert row.scalar() == "Acme", "Regenerate must persist the LLM suggestion"


@pytest.mark.parametrize("bare", [False, True])
async def test_disabled_brand_preserves_storage_and_grants_and_reenables_without_enrollment(
    admin_client, monkeypatch, bare
):
    """Optional contribution removal hides its catalog row, retaining durable user decisions and bytes."""
    import uuid

    from agentflow_core import content_paths
    from agentflow_core.bootstrap.tenant_bootstrap import _upsert_resource_defaults
    from agentflow_core.config import settings
    from agentflow_core.content_sources import registry as registries
    from agentflow_core.content_sources.first_party import BRAND_MODULE, default_content_roots
    from agentflow_core.skills.defaults import skill_id_for
    from agentflow_core.skills.skill import list_skills

    db = await get_database()
    brand_id = skill_id_for("brand")
    agent_ids = [str(uuid.uuid4()) for _ in range(3)]
    async with admin_client as client:
        response = await client.put("/api/v1/brand-profile", json={"company_name": "Retained Brand"})
        assert response.status_code == 200, response.text
        async with db.async_session_factory() as session:
            for index, agent_id in enumerate(agent_ids):
                await session.execute(
                    sa.text("INSERT INTO agents(id,name,is_system_agent,archived_at) VALUES(:id,:name,false,NULL)"),
                    {"id": agent_id, "name": f"BrandIntent{index}"},
                )
            for agent_id, active in zip(agent_ids[:2], (True, False), strict=True):
                await session.execute(
                    sa.text(
                        "INSERT INTO agent_skills(agent_id,skill_id,archived_at,assignment_source) "
                        "VALUES(:agent,CAST(:skill AS uuid),CASE WHEN :active THEN NULL ELSE now() END,'user')"
                    ),
                    {"agent": agent_id, "skill": brand_id, "active": active},
                )
            await session.execute(
                sa.text(
                    "UPDATE tenant_config SET website_url='https://saved.example', "
                    "logo_url='https://saved.example/logo.svg' "
                    "WHERE id=CAST(:id AS uuid)"
                ),
                {"id": CONFIG_SINGLETON},
            )
            original_body = (
                await session.execute(sa.text("SELECT body FROM skills WHERE id=CAST(:id AS uuid)"), {"id": brand_id})
            ).scalar_one()
            original_files = (
                await session.execute(
                    sa.text("SELECT path,content FROM skill_files WHERE skill_id=CAST(:id AS uuid) ORDER BY path"),
                    {"id": brand_id},
                )
            ).all()
            live_grants = (
                await session.scalars(
                    sa.text("SELECT agent_id || '/' || skill_id FROM agent_skills WHERE archived_at IS NULL")
                )
            ).all()
            await session.commit()
        try:
            monkeypatch.setattr(content_paths, "AGENTFLOW_DEFAULT_CONTENT_ENABLED", not bare)
            monkeypatch.setattr(settings.settings, "AGENTFLOW_FIRST_PARTY_MODULES", ())
            monkeypatch.setattr(registries, "extension_registry", registries.ExtensionRegistry())
            monkeypatch.setattr(settings.settings, "AGENTFLOW_EXTENSION_MODULES", ())
            default_content_roots.cache_clear()
            await _upsert_resource_defaults(db)
            assert "brand" not in {skill.name for skill in await list_skills(db=db, agent_id=str(agent_ids[0]))}
            response = await client.put("/api/v1/brand-profile", json={"company_name": "Manual while disabled"})
            assert response.status_code == 200, response.text
            assert response.json()["autofill_available"] is False
            assert (await client.get("/api/v1/brand-profile")).json()["autofill_available"] is False
            response = await client.put("/api/v1/tenant/brand-assets", json={"logo_url": None})
            assert response.status_code == 200, response.text
            assert response.json()["website_url"] == "https://saved.example"
            assert response.json()["logo_url"] is None
            response = await client.post("/api/v1/brand-profile/regenerate")
            assert response.status_code == 503, response.text
            assert response.json()["code"] == "brand_unavailable"
            async with db.async_session_factory() as session:
                assert (
                    await session.execute(
                        sa.text("SELECT body FROM skills WHERE id=CAST(:id AS uuid)"), {"id": brand_id}
                    )
                ).scalar_one() == original_body
                assert (
                    await session.execute(
                        sa.text("SELECT path,content FROM skill_files WHERE skill_id=CAST(:id AS uuid) ORDER BY path"),
                        {"id": brand_id},
                    )
                ).all() == original_files
                assert (
                    await session.execute(
                        sa.text(
                            "SELECT (archived_at IS NULL) AS is_active,assignment_source FROM agent_skills WHERE "
                            "skill_id=CAST(:id AS uuid) AND agent_id=ANY(:ids) ORDER BY is_active DESC"
                        ),
                        {"id": brand_id, "ids": agent_ids},
                    )
                ).all() == [(True, "user"), (False, "user")]
            monkeypatch.setattr(settings.settings, "AGENTFLOW_FIRST_PARTY_MODULES", (BRAND_MODULE,))
            default_content_roots.cache_clear()
            await _upsert_resource_defaults(db)
            assert "brand" in {skill.name for skill in await list_skills(db=db, agent_id=str(agent_ids[0]))}
            assert "brand" not in {skill.name for skill in await list_skills(db=db, agent_id=str(agent_ids[1]))}
            assert "brand" not in {skill.name for skill in await list_skills(db=db, agent_id=str(agent_ids[2]))}
            restored = (await client.get("/api/v1/brand-profile")).json()
            assert restored["company_name"] == "Manual while disabled"
            assert restored["autofill_available"] is True
        finally:
            monkeypatch.undo()
            default_content_roots.cache_clear()
            # The narrowed syncs above hid every other first-party skill; later tests in this session need them.
            await _upsert_resource_defaults(db)
            async with db.async_session_factory() as session:
                # The sync archived the bundled agents' grants of those skills, and never grants them again.
                await session.execute(
                    sa.text(
                        "UPDATE agent_skills SET archived_at = NULL WHERE agent_id || '/' || skill_id = ANY(:grants)"
                    ),
                    {"grants": live_grants},
                )
                await session.execute(sa.text("DELETE FROM agents WHERE id=ANY(:ids)"), {"ids": agent_ids})
                await session.commit()


async def test_independent_static_brand_survives_disabled_pack_and_template_refuses_before_write(
    admin_client, monkeypatch, tmp_path
):
    from agentflow_core import content_paths
    from agentflow_core.bootstrap.tenant_bootstrap import _upsert_resource_defaults
    from agentflow_core.config import settings
    from agentflow_core.content_sources import registry
    from agentflow_core.content_sources.first_party import default_content_roots
    from agentflow_core.first_party.brand import BrandUnavailableError
    from agentflow_core.first_party.brand.brand_profile_service import is_managed_brand_skill
    from agentflow_core.skills.defaults import clear_skill_defaults_cache

    root = tmp_path / "skills" / "brand"
    root.mkdir(parents=True)
    document = "---\ndescription: Independent customer brand\n---\nCustomer-owned static brand content.\n"
    (root / "SKILL.md").write_text(document)
    monkeypatch.setattr(settings.settings, "AGENTFLOW_FIRST_PARTY_MODULES", ())
    monkeypatch.setattr(settings.settings, "AGENTFLOW_EXTENSION_MODULES", ())
    monkeypatch.setattr(registry, "extension_registry", registry.ExtensionRegistry())
    monkeypatch.setattr(content_paths, "AGENTFLOW_BASE_CONTENT_PATHS", (str(tmp_path),))
    content_paths._base_content_dirs.cache_clear()
    default_content_roots.cache_clear()
    db = await get_database()
    try:
        await _upsert_resource_defaults(db)
        assert not is_managed_brand_skill("brand", is_system_skill=True)
        async with admin_client as client:
            response = await client.put("/api/v1/brand-profile", json={"company_name": "Independent facts"})
            assert response.status_code == 200, response.text
        async with db.async_session_factory() as session:
            saved = (await session.execute(sa.text("SELECT body,updated_at FROM skills WHERE name='brand'"))).one()
            assert saved.body == "Customer-owned static brand content."
        (root / "SKILL.md").unlink()
        (root / "SKILL.md.j2").write_text(document)
        clear_skill_defaults_cache()
        with pytest.raises(BrandUnavailableError, match="Templated skills require"):
            await _upsert_resource_defaults(db)
        async with db.async_session_factory() as session:
            assert (
                await session.execute(sa.text("SELECT body,updated_at FROM skills WHERE name='brand'"))
            ).one() == saved
    finally:
        monkeypatch.undo()
        content_paths._base_content_dirs.cache_clear()
        default_content_roots.cache_clear()
        clear_skill_defaults_cache()
        # Restore the session's full catalog; the narrowed syncs above hid every other first-party skill.
        await _upsert_resource_defaults(db)
