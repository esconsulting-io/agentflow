from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from app.endpoints import agents, shared
from framework.context.tool_context import set_auth_principal
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.mark.parametrize(
    ("token_use", "scopes", "visible"),
    [
        ("user_exchange", (), False),
        ("user_exchange", ("agentflow:admin",), True),
        ("runtime_session", ("agentflow:admin",), False),
    ],
)
async def test_authoring_agent_catalog_and_direct_access(monkeypatch, token_use, scopes, visible):
    """A customer cannot discover or address the code-owned admin agent by UUID."""
    principal = authenticated_principal_fixture(
        user_id="auth0|author", tenant_name="tenant", token_use=token_use, token_scopes=scopes
    )
    main = SimpleNamespace(name="MainAgent", config=SimpleNamespace(available=True))
    author = SimpleNamespace(name="ResourceAuthorAgent", config=SimpleNamespace(available=True))
    entries = [(main, {"id": "main", "parent_ids": []}), (author, {"id": "author", "parent_ids": []})]
    monkeypatch.setattr(agents, "get_agent_registry", lambda: object())
    monkeypatch.setattr(agents, "list_agent_catalog", AsyncMock(return_value=entries))

    async def listed(include_unavailable: bool = False) -> list[str]:
        return list((await agents._catalog(principal, include_unavailable=include_unavailable))[0])

    monkeypatch.setattr(
        shared, "get_agent_registry", lambda: SimpleNamespace(get_agent_by_id=AsyncMock(return_value=author))
    )
    set_auth_principal(principal)
    try:
        assert await listed() == (["main", "author"] if visible else ["main"])
        if token_use == "runtime_session":
            assert await listed(include_unavailable=True) == ["main"]
        if visible:
            assert await shared.get_agent_by_id("author") is author
        else:
            with pytest.raises(HTTPException) as denied:
                await shared.get_agent_by_id("author")
            assert denied.value.status_code == 403
    finally:
        set_auth_principal(None)


async def test_authoring_agent_rejects_customer_dispatch_before_execution():
    from agents.resource_author_agent import ResourceAuthorAgent

    principal = authenticated_principal_fixture(
        user_id="auth0|customer", tenant_name="tenant", token_use="runtime_session"
    )
    set_auth_principal(principal)
    try:
        with pytest.raises(PermissionError, match="Tenant admin permission required"):
            async for _ in ResourceAuthorAgent().run("Create a tool"):
                pytest.fail("Customer dispatch must not produce events")
    finally:
        set_auth_principal(None)


@pytest.mark.parametrize("resource_type,name", [("skill", "skill-authoring"), ("artifact_type", "draft_tool")])
def test_core_customer_can_use_assigned_authoring_resources(resource_type, name):
    from framework.execution.scoped_runtime import runtime_resource_is_enabled

    principal = authenticated_principal_fixture(
        user_id="auth0|customer", tenant_name="tenant", token_use="runtime_session", token_scopes=("agentflow:*",)
    )
    assert runtime_resource_is_enabled(principal, resource_type=resource_type, resource_name=name) is True
    assert runtime_resource_is_enabled(principal, resource_type="artifact_type", resource_name="report") is True


async def test_customer_skill_creation_is_denied_before_database_access(monkeypatch):
    from app.api_errors import ApiError
    from app.endpoints import skills

    database = AsyncMock()
    monkeypatch.setattr(skills, "get_database", database)
    principal = authenticated_principal_fixture(user_id="auth0|customer", tenant_name="tenant")
    with pytest.raises(ApiError) as denied:
        await skills.create_skill(
            skills.SkillCreateRequest(name="customer-skill", description="A skill"),
            principal,
            http_request=Request({"type": "http", "headers": []}),
        )
    assert (denied.value.status_code, denied.value.body.code) == (403, "permission_denied")
    database.assert_not_awaited()


@pytest.mark.parametrize("scope", ["skills:write", "tools:write", "artifacts:write"])
def test_runtime_resource_write_scope_cannot_authorize_creation(scope):
    from app.endpoints.control_plane_permissions import require_resource_scope_for_machine

    principal = authenticated_principal_fixture(
        user_id="auth0|customer",
        tenant_name="tenant",
        token_use="runtime_session",
        token_scopes=("agentflow:admin", scope),
    )
    with pytest.raises(HTTPException) as denied:
        require_resource_scope_for_machine(principal, scope, admin_scopes=())
    assert denied.value.status_code == 403
