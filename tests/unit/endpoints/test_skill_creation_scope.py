from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
import pytest
from starlette.requests import Request

from agentflow_core.app.endpoints import catalog_scope, skills
from agentflow_core.plugins.contracts import ScopeOption, ScopePath, ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.skills import build_skill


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
    session = AsyncMock()
    session.__aenter__.return_value = session
    transaction = AsyncMock()
    session.begin = Mock(return_value=transaction)
    db.async_session_factory = Mock(return_value=session)
    selection = AsyncMock(return_value=("external", path))
    monkeypatch.setattr(catalog_scope, "resolve_verified_scope_selection", selection)
    monkeypatch.setattr(skills, "resolve_admin_scope_selection", selection, raising=False)
    monkeypatch.setattr(skills, "AgentAssignmentStore", lambda owner: owner)
    monkeypatch.setattr(skills, "ContentCatalogStore", lambda db: db)
    monkeypatch.setattr(skills, "get_database", AsyncMock(return_value=db))
    # The committed skill is read back for the response.
    read_back = AsyncMock(return_value=created)
    monkeypatch.setattr(skills, "get_skill_by_id", read_back)
    db.get_agent_refs_by_skill.return_value = {created.id: []}
    monkeypatch.setattr(skills, "list_skill_file_entries", AsyncMock(return_value={created.id: []}))
    monkeypatch.setattr(skills, "record_catalog_mutation", AsyncMock())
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
    assert response.status_code == 201
    assert response.json()["id"] == created.id
    assert response.json()["name"] == created.name
    assert read_back.await_args.args[1] == UUID(created.id)
    selection.assert_awaited_once()
    assert selection.await_args.args[0].headers["x-agentflow-scope-id"] == leaf.scope_id
    assert selection.await_args.args[1] == principal
    assert db.create_db_skill.await_args.kwargs["creation_scope_path"] == (root, leaf)
    assert db.create_db_skill.await_args.kwargs["session"] is session
    session.begin.assert_called_once_with()
    transaction.__aexit__.assert_awaited_once()


async def test_rejected_scope_never_creates_a_tenant_skill(monkeypatch):
    db = AsyncMock()
    monkeypatch.setattr(skills, "AgentAssignmentStore", lambda owner: owner)
    monkeypatch.setattr(skills, "ContentCatalogStore", lambda db: db)
    monkeypatch.setattr(skills, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(
        skills,
        "resolve_admin_scope_selection",
        AsyncMock(side_effect=HTTPException(403, "Invalid scope")),
        raising=False,
    )
    with pytest.raises(HTTPException) as denied:
        await skills.create_skill(
            skills.SkillCreateRequest(name="studio-summary", description="Summarize supplied notes"),
            authenticated_principal_fixture(
                user_id="admin@example.com", tenant_name="studio", token_scopes=("agentflow:admin",)
            ),
            http_request=Request({"type": "http", "headers": [(b"x-agentflow-scope-id", b"unauthorized")]}),
        )
    assert denied.value.status_code == 403
    db.create_db_skill.assert_not_awaited()
