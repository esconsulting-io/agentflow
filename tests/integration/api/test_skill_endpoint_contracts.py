"""Skill endpoint contracts through real HTTP and PostgreSQL writes.

Covers the upload parser's bundle-only directives, ``required_artifacts`` and
``required_skills``, bundled ``required_skills`` converging to the skill row and
the tool catalog's skill closure, authorize-before-load on skill mutations, the
creator's ``editable`` flag, and the wire shape the SPA reads.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import os
from pathlib import Path
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.skills import get_skill
from framework.skills.defaults import scan_skill_root
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

_SKILL_FIELDS = [
    "id",
    "name",
    "description",
    "tags",
    "required_tools",
    "required_skills",
    "required_artifacts",
    "available",
    "available_in_catalog",
    "registered_to_agent",
    "origin",
    "editable",
    "managed",
    "created_by_user_id",
    "created_at",
    "updated_at",
    "revision",
    "owner_scope",
    "agents",
    "default_for_new_agent",
]


def _principal(subject: str):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(subject),
        email=f"{subject.split('|')[-1]}@example.com",
        tenant_name=os.environ["TENANT"],
        principal_type="user",
        token_scopes=[],
        raw_token=None,
    )


# The development bypass principal is the tenant admin; any other user is not. Built per test so
# collection never reads TENANT, which the session database sets after collection-time imports.
def _admin():
    return _principal("dev|local-dev-user")


def _member():
    return _principal("auth0|skills-member")


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    set_current_tenant(os.environ["TENANT"])
    await close_database()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
            yield http_client
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        await close_database()
        set_current_tenant(None)


def _act_as(principal) -> None:
    app.dependency_overrides[get_current_user] = lambda: principal


async def _delete_skill(skill_id: str) -> None:
    db = await get_database()
    await db.delete_db_skill(skill_id)


@pytest.mark.asyncio
async def test_uploaded_required_artifacts_survive_preview_create_and_reload(client: AsyncClient) -> None:
    name = f"report-guide-{uuid4().hex[:12]}"
    _act_as(_admin())
    preview = await client.post(
        "/api/v1/skills/import-preview",
        json={
            "files": {
                f"{name}/SKILL.md": (
                    "---\ndescription: Write reports.\nrequired_artifacts: [report]\n---\nUse the report artifact.\n"
                ),
                f"{name}/references/outline.md": "Outline.",
            }
        },
    )
    assert preview.status_code == 200, preview.text
    draft = preview.json()
    assert draft["required_artifacts"] == ["report"]
    assert draft["files"] == {"references/outline.md": "Outline."}

    created = await client.post("/api/v1/skills", json=draft)
    assert created.status_code == 200, created.text
    skill_id = created.json()["id"]
    try:
        detail = created.json()
        assert list(detail) == [*_SKILL_FIELDS, "body", "frontmatter", "files"]
        assert detail["required_artifacts"] == ["report"]
        assert detail["origin"] == "custom"
        assert detail["editable"] is True
        assert detail["files"] == [{"path": "references/outline.md", "size": len(b"Outline.")}]

        stored = await get_skill(await get_database(), skill_id)
        assert stored is not None
        assert stored.required_artifacts == frozenset({"report"})

        listed = await client.get("/api/v1/skills")
        assert listed.status_code == 200, listed.text
        [row] = [item for item in listed.json() if item["id"] == skill_id]
        assert list(row) == _SKILL_FIELDS
        assert row["editable"] is True

        with_files = await client.get("/api/v1/skills", params={"include_files": "true"})
        assert with_files.status_code == 200, with_files.text
        [row] = [item for item in with_files.json() if item["id"] == skill_id]
        assert list(row) == [*_SKILL_FIELDS, "files"]
    finally:
        await _delete_skill(skill_id)


@pytest.mark.asyncio
async def test_uploaded_required_skills_survive_preview_create_and_reload_but_not_update(client: AsyncClient) -> None:
    name = f"canvas-guide-{uuid4().hex[:12]}"
    _act_as(_admin())
    self_required = await client.post(
        "/api/v1/skills/import-preview",
        json={"files": {f"{name}/SKILL.md": f"---\ndescription: Loops.\nrequired_skills: [{name}]\n---\nBody.\n"}},
    )
    assert self_required.status_code == 422, self_required.text
    assert f"Skill '{name}' cannot require itself" in self_required.json()["detail"]

    preview = await client.post(
        "/api/v1/skills/import-preview",
        json={
            "files": {
                f"{name}/SKILL.md": (
                    "---\ndescription: Draw canvases.\nrequired_skills: [html-template-registry]\n---\nUse templates.\n"
                )
            }
        },
    )
    assert preview.status_code == 200, preview.text
    draft = preview.json()
    assert draft["required_skills"] == ["html-template-registry"]
    assert "required_skills" not in draft["frontmatter"]

    created = await client.post("/api/v1/skills", json=draft)
    assert created.status_code == 200, created.text
    skill_id = created.json()["id"]
    try:
        assert created.json()["required_skills"] == ["html-template-registry"]
        stored = await get_skill(await get_database(), skill_id)
        assert stored is not None
        assert stored.required_skills == frozenset({"html-template-registry"})
        listed = await client.get("/api/v1/skills")
        [row] = [item for item in listed.json() if item["id"] == skill_id]
        assert row["required_skills"] == ["html-template-registry"]

        update = await client.put(f"/api/v1/skills/{skill_id}", json={"required_skills": []})
        assert update.status_code == 422, update.text
        reloaded = await get_skill(await get_database(), skill_id)
        assert reloaded is not None
        assert reloaded.required_skills == frozenset({"html-template-registry"})
    finally:
        await _delete_skill(skill_id)


@pytest.mark.asyncio
async def test_bundled_required_skills_converge_to_rows_and_the_tool_catalog_closure(client: AsyncClient) -> None:
    """Fails when a bundled skill's ``required_skills`` frontmatter does not reach its row, or when a tool's
    ``@tool(required_skills=...)`` closure through that row drifts from the catalog response."""
    _act_as(_admin())
    for skill_name in ("html-canvas", "motion-html-canvas"):
        stored = await get_skill(await get_database(), skill_name)
        assert stored is not None
        assert stored.required_skills == frozenset({"html-template-registry"})
        detail = await client.get(f"/api/v1/skills/{skill_name}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["required_skills"] == ["html-template-registry"]

    catalog = await client.get("/api/v1/agent/tools/catalog")
    assert catalog.status_code == 200, catalog.text
    tools = {tool["name"]: tool for tool in catalog.json()}
    expected = {
        "create_html_canvas": (["load_skill"], ["html-canvas", "html-template-registry"]),
        "create_motion_html_canvas": (["load_skill"], ["html-template-registry", "motion-html-canvas"]),
        "create_podcast_episode": (["load_skill"], ["podcast-production"]),
        "planning": (["update_plan", "load_skill"], ["planning"]),
    }
    for tool_name, (required_tools, required_skills) in expected.items():
        assert (tools[tool_name]["required_tools"], tools[tool_name]["required_skills"]) == (
            required_tools,
            required_skills,
        ), tool_name
    detail = await client.get(f"/api/v1/agent/tools/catalog/{tools['create_html_canvas']['id']}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["required_skills"] == ["html-canvas", "html-template-registry"]


@pytest.mark.asyncio
@pytest.mark.parametrize("directive", ["agents: [MainAgent]", "enabled_env: FEATURE_FLAG"])
async def test_upload_rejects_bundle_only_directives(client: AsyncClient, directive: str) -> None:
    name = f"bundled-{uuid4().hex[:12]}"
    _act_as(_admin())
    preview = await client.post(
        "/api/v1/skills/import-preview",
        json={"files": {"SKILL.md": f"---\nname: {name}\ndescription: Bundled only.\n{directive}\n---\nBody.\n"}},
    )

    assert preview.status_code == 422, preview.text
    assert "only valid for bundled skills" in preview.json()["detail"]
    assert await get_skill(await get_database(), name, include_disabled=True) is None


@pytest.mark.asyncio
async def test_non_admin_mutations_are_forbidden_before_the_skill_is_loaded(client: AsyncClient) -> None:
    name = f"guarded-{uuid4().hex[:12]}"
    _act_as(_admin())
    created = await client.post("/api/v1/skills", json={"name": name, "description": "Guarded skill.", "body": "B."})
    assert created.status_code == 200, created.text
    skill_id = created.json()["id"]
    missing = f"missing-{uuid4().hex[:12]}"
    try:
        _act_as(_member())
        for target in (skill_id, missing):
            update = await client.put(f"/api/v1/skills/{target}", json={"description": "Changed."})
            assert update.status_code == 403, update.text
            delete = await client.delete(f"/api/v1/skills/{target}")
            assert delete.status_code == 403, delete.text

        stored = await get_skill(await get_database(), skill_id)
        assert stored is not None
        assert stored.description == "Guarded skill."
    finally:
        await _delete_skill(skill_id)


def test_skill_folder_with_both_markdown_and_template_is_rejected(tmp_path: Path) -> None:
    skill_dir = tmp_path / "ambiguous"
    skill_dir.mkdir()
    for filename in ("SKILL.md", "SKILL.md.j2"):
        (skill_dir / filename).write_text("---\ndescription: Ambiguous.\n---\nBody.\n", encoding="utf-8")

    with pytest.raises(ValueError, match="contains both SKILL.md and SKILL.md.j2"):
        scan_skill_root(tmp_path, strict=True)
    assert scan_skill_root(tmp_path, strict=False) == []
