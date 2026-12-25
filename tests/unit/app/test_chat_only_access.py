"""Chat-only tenants: who is limited, and that the shared authentication dependencies refuse every unlisted route."""

from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
import pytest

from agentflow_core.app import agent_chat_execution
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.chat_only_access import CHAT_ONLY_ROUTES
from agentflow_core.app.endpoints import admin_scopes
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.app.middleware.auth import dependencies
from agentflow_core.config.settings import settings
from agentflow_core.identity.authorization import principal_is_chat_only
from tests.fixtures.principals import authenticated_principal_fixture

MEMBER = {"user_id": "member", "token_scopes": ("agentflow:conversations",)}


@pytest.fixture(autouse=True)
def _listed_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS", frozenset({"contoso"}))


@pytest.mark.parametrize(
    ("principal", "limited"),
    [
        ({**MEMBER, "tenant_name": "contoso"}, True),
        ({**MEMBER, "tenant_name": "contoso", "token_scopes": ("agentflow:agents:write",)}, True),
        ({**MEMBER, "tenant_name": "fabrikam"}, False),
        ({**MEMBER, "tenant_name": "contoso", "token_scopes": ("agentflow:admin",)}, False),
        ({**MEMBER, "tenant_name": "contoso", "principal_type": "machine"}, False),
    ],
)
def test_only_non_admin_users_of_a_listed_tenant_are_limited(principal: dict, limited: bool) -> None:
    assert principal_is_chat_only(authenticated_principal_fixture(**principal)) is limited


@pytest.mark.parametrize(
    "dependency", [dependencies.get_current_user, dependencies.get_current_principal, dependencies.get_optional_user]
)
def test_every_authentication_dependency_refuses_a_route_that_is_not_listed(
    monkeypatch: pytest.MonkeyPatch, dependency
) -> None:
    """Fails if a read, a write, an extension route or another method of a listed path reaches its handler."""
    tenant = "contoso"

    async def verify(_request, _token, *, purpose):
        return "user", {}

    async def build(_claims, **_kwargs):
        return authenticated_principal_fixture(**MEMBER, tenant_name=tenant)

    monkeypatch.setattr(dependencies, "verify_token_for_request", verify)
    monkeypatch.setattr(dependencies, "build_user_principal", build)
    app = FastAPI(dependencies=[Depends(dependency)])
    app.add_exception_handler(ApiError, api_error_handler)
    for path in ("/api/v1/agents/{agent_id}", "/api/v1/memories", "/api/v1/installed-extension/things"):
        app.add_api_route(path, lambda: "reached", methods=["GET", "POST"])
    client = TestClient(app, headers={"Authorization": "Bearer token"})

    assert client.get("/api/v1/agents/a1").json() == "reached"
    for method, path in (
        ("POST", "/api/v1/agents/a1"),
        ("GET", "/api/v1/memories"),
        ("POST", "/api/v1/memories"),
        ("GET", "/api/v1/installed-extension/things"),
    ):
        refused = client.request(method, path)
        assert (refused.status_code, refused.json()["code"]) == (403, "chat_only_member"), (method, path)

    # The web app offers a member chat only after this route's own refusal.
    app.include_router(admin_scopes.router, prefix="/api/v1")
    assert client.get("/api/v1/admin/scopes/providers").json()["code"] == "tenant_admin_required"

    tenant = "fabrikam"
    assert client.post("/api/v1/memories").json() == "reached"


def test_every_listed_route_exists() -> None:
    """Fails if a route is renamed without its entry, which would silently refuse it to chat-only members."""
    from agentflow_core.app.asgi import app

    routes = {(method, route.path) for route in app.routes if isinstance(route, APIRoute) for method in route.methods}
    assert CHAT_ONLY_ROUTES - routes == set()


async def test_a_chat_that_asks_for_a_callback_is_refused_before_it_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if a member can make the server POST a finished turn to an address they chose."""
    started: list[str] = []

    async def resolve(_request, principal):
        return principal

    async def execute(**kwargs):
        started.append(kwargs["current_user"].tenant_name)

    monkeypatch.setattr(agent_chat_execution, "get_execution_principal", resolve)
    monkeypatch.setattr(agent_chat_execution, "execute_agent_chat", execute)

    async def start(tenant: str, **callback: str) -> None:
        await agent_chat_execution.start_agent_chat(
            BaseAgentRequest(message="hi", message_id="up_1", stream=False, **callback),
            id="agent",
            current_user=authenticated_principal_fixture(**MEMBER, tenant_name=tenant),
        )

    callback = {"callback_url": "https://caller.example/hook", "callback_secret": "s" * 40}
    with pytest.raises(ApiError) as refused:
        await start("contoso", **callback)
    assert (refused.value.status_code, refused.value.code) == (403, "chat_only_member")
    assert started == []

    await start("contoso")
    await start("fabrikam", **callback)
    assert started == ["contoso", "fabrikam"]
