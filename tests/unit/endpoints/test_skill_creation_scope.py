from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
import pytest
from starlette.requests import Request

from app.endpoints import catalog_scope, skills
from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef
from framework.skills import Skill
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.skills import build_skill

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _detail_response(skill: Skill) -> skills.SkillDetailResponse:
    return skills.SkillDetailResponse(
        id=skill.id,
        name=skill.name,
        description=skill.description,
        tags=[],
        required_tools=[],
        required_skills=[],
        required_artifacts=[],
        available=True,
        available_in_catalog=True,
        registered_to_agent=None,
        origin="custom",
        editable=True,
        managed=False,
        created_by_user_id=None,
        created_at=None,
        updated_at=None,
        revision=1,
        owner_scope=None,
        agents=[],
        default_for_new_agent=False,
        body=skill.require_body(),
        frontmatter={},
        files=[],
    )


@pytest.mark.parametrize("scope_type", ["hq", "account"])
async def test_chat_skill_creation_forwards_verified_scope_to_atomic_storage(monkeypatch, scope_type):
    principal = authenticated_principal_fixture(
        user_id="admin@example.com", tenant_name="studio", token_scopes=("agentflow:admin",)
    )
    root = ScopeRef(provider="external", scope_type="product", scope_id=str(uuid4()))
    leaf = ScopeRef(provider="external", scope_type=scope_type, scope_id=str(uuid4()))
    path = ScopePath(
        segments=(ScopeOption(ref=root, display_name="Product"), ScopeOption(ref=leaf, display_name="Selected"))
    )
    created = build_skill(
        id=str(uuid4()),
        name="studio-summary",
        description="Summarize supplied studio notes",
        body="Use supplied facts.",
    )
    db = AsyncMock()
    db.create_db_skill.return_value = {"id": created.id}
    selection = AsyncMock(return_value=("external", path))
    monkeypatch.setattr(catalog_scope, "resolve_verified_scope_selection", selection)
    monkeypatch.setattr(skills, "resolve_admin_scope_selection", selection, raising=False)
    monkeypatch.setattr(skills, "_require_skill_write", AsyncMock())
    monkeypatch.setattr(skills, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(skills, "get_skill", AsyncMock(side_effect=[None, created]))
    monkeypatch.setattr(skills, "_load_skill_detail", AsyncMock(return_value=_detail_response(created)))
    monkeypatch.setattr(skills, "record_audit_event", AsyncMock())
    monkeypatch.setattr(skills, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)
    app = FastAPI()
    app.include_router(skills.router)
    app.dependency_overrides[skills.get_current_user] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/skills",
            headers={"x-agentflow-scope-id": leaf.scope_id},
            json={"name": created.name, "description": created.description, "body": created.body},
        )
    assert response.json()["id"] == created.id
    assert response.status_code == 200
    selection.assert_awaited_once()
    assert selection.await_args.args[0].headers["x-agentflow-scope-id"] == leaf.scope_id
    assert selection.await_args.args[1] == principal
    assert db.create_db_skill.await_args.kwargs["creation_scope_path"] == (root, leaf)


async def test_rejected_scope_never_creates_a_tenant_skill(monkeypatch):
    db = AsyncMock()
    monkeypatch.setattr(skills, "_require_skill_write", AsyncMock())
    monkeypatch.setattr(skills, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(
        skills,
        "resolve_admin_scope_selection",
        AsyncMock(side_effect=HTTPException(403, "Invalid scope")),
        raising=False,
    )
    with pytest.raises(HTTPException) as denied:
        await skills.create_skill(
            skills.SkillDraftContent(name="studio-summary", description="Summarize supplied notes"),
            authenticated_principal_fixture(user_id="admin@example.com", tenant_name="studio"),
            http_request=Request({"type": "http", "headers": [(b"x-agentflow-scope-id", b"unauthorized")]}),
        )
    assert denied.value.status_code == 403
    db.create_db_skill.assert_not_awaited()
