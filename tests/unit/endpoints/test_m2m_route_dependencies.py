from __future__ import annotations

from fastapi.routing import APIRoute
import pytest

from app.endpoints import direct_runs as direct_run_mod, internal_evals as _internal_evals
from app.endpoints.conversations import router as conversations_router
from app.endpoints.execution import internal_router as evals_internal_router, router as execution_router
from app.endpoints.llm import router as llm_router
from app.endpoints.management import router as management_router
from app.endpoints.meta import router as meta_router
from app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE, MACHINE_CONVERSATIONS_SCOPE
from app.endpoints.subagents import router as subagents_router
from app.endpoints.tenant_provisioning import router as tenant_provisioning_router
from app.endpoints.tools import router as tools_router
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from tests.fixtures.principals import authenticated_principal_fixture


def _get_route(router, path: str, method: str | None = None) -> APIRoute:
    for route in router.routes:
        if isinstance(route, APIRoute) and route.path == path and (method is None or method in route.methods):
            return route
    raise AssertionError(f"Route not found: {path}")


def test_chat_route_uses_current_principal_dependency() -> None:
    route = _get_route(execution_router, "/agent/{id}/chat")
    dependency_calls = {dependency.call for dependency in route.dependant.dependencies}

    assert get_current_principal in dependency_calls


def test_llm_chat_route_uses_current_principal_dependency() -> None:
    # /llm/chat is a plain ephemeral completion; service backends (journey
    # orchestration, eval runners) call it with client-credentials machine
    # tokens, so it accepts machine principals like /agent/{id}/chat does.
    # Endpoint code still gates machines through
    # require_user_or_scoped_machine_principal(agentflow:agent:chat).
    route = _get_route(llm_router, "/llm/chat")
    dependency_calls = {dependency.call for dependency in route.dependant.dependencies}

    assert get_current_principal in dependency_calls
    assert get_current_user not in dependency_calls


def test_direct_run_routes_declare_agent_chat_scope() -> None:
    for path in (
        "/agent/{id}/tools/{tool_id}/run",
        "/agent/{id}/subagents/{subagent_id}/run",
    ):
        route = _get_route(execution_router, path, "POST")
        principal_dependencies = [
            dependency for dependency in route.dependant.dependencies if dependency.call is get_current_principal
        ]
        dependency_calls = {dependency.call for dependency in route.dependant.dependencies}

        assert len(principal_dependencies) == 1
        assert principal_dependencies[0].oauth_scopes == [MACHINE_AGENT_CHAT_SCOPE]
        assert get_current_user not in dependency_calls


@pytest.mark.asyncio
async def test_direct_subagent_rejects_machine_without_agent_chat_scope() -> None:
    request = direct_run_mod.SubAgentCallRequest(
        message="Run the specialist",
        message_id="message-1",
        stream=False,
    )
    machine_without_chat_scope = authenticated_principal_fixture(
        user_id="service-client",
        tenant_name="syncly",
        principal_type="machine",
        token_scopes=["agentflow:conversations"],
    )

    with pytest.raises(direct_run_mod.HTTPException) as exc_info:
        await direct_run_mod.run_sub_agent_directly(
            request,
            id="parent-agent",
            subagent_id="specialist",
            current_user=machine_without_chat_scope,
            credentials=None,
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine token is missing required scope for direct sub-agent execution."


def test_conversation_list_routes_declare_delegated_user_scope() -> None:
    for path in ("/conversations", "/conversations/counts"):
        route = _get_route(conversations_router, path, "GET")
        principal_dependencies = [
            dependency for dependency in route.dependant.dependencies if dependency.call is get_current_principal
        ]

        assert len(principal_dependencies) == 1
        assert principal_dependencies[0].oauth_scopes == [MACHINE_CONVERSATIONS_SCOPE]


def test_agents_route_uses_current_user_dependency() -> None:
    # /agents is mounted via meta_router (W2.9-era URL consolidation);
    # it's a user-auth endpoint — m2m clients use /internal/evals/agents
    # via the eval runner, not /api/v1/agents.
    route = _get_route(meta_router, "/agents")
    dependency_calls = {dependency.call for dependency in route.dependant.dependencies}

    assert get_current_user in dependency_calls


def test_internal_eval_models_route_uses_current_principal_dependency() -> None:
    # /api/v1/models is user-auth. Eval dashboards load the catalog through
    # /internal/evals/models with the same machine scope as /internal/evals/agents.
    route = _get_route(evals_internal_router, "/internal/evals/models", "GET")
    dependency_calls = {dependency.call for dependency in route.dependant.dependencies}

    assert route.endpoint is _internal_evals.list_eval_models_internal
    assert get_current_principal in dependency_calls
    assert get_current_user not in dependency_calls


def test_subagent_management_routes_use_current_principal_dependency() -> None:
    # These routes allow normal users, plus scoped M2M tenant-admin principals.
    # The endpoint code still gates machine principals through
    # require_tenant_admin_principal(agentflow:admin).
    missing_principal = []
    unexpected_user_dependency = []
    for route in subagents_router.routes:
        if not isinstance(route, APIRoute):
            continue
        dependency_calls = {dependency.call for dependency in route.dependant.dependencies}
        route_label = f"{sorted(route.methods)} {route.path}"
        if get_current_principal not in dependency_calls:
            missing_principal.append(route_label)
        if get_current_user in dependency_calls:
            unexpected_user_dependency.append(route_label)

    assert missing_principal == []
    assert unexpected_user_dependency == []


def test_tenant_provisioning_routes_use_current_principal_dependency() -> None:
    missing_principal = []
    unexpected_user_dependency = []
    for route in tenant_provisioning_router.routes:
        if not isinstance(route, APIRoute):
            continue
        dependency_calls = {dependency.call for dependency in route.dependant.dependencies}
        route_label = f"{sorted(route.methods)} {route.path}"
        if get_current_principal not in dependency_calls:
            missing_principal.append(route_label)
        if get_current_user in dependency_calls:
            unexpected_user_dependency.append(route_label)

    assert missing_principal == []
    assert unexpected_user_dependency == []


@pytest.mark.parametrize("router", [management_router, tools_router], ids=["management", "tools"])
def test_control_plane_routes_require_current_user_dependency(router) -> None:
    missing_auth = []
    for route in router.routes:
        if not isinstance(route, APIRoute):
            continue
        dependency_calls = {dependency.call for dependency in route.dependant.dependencies}
        if get_current_user not in dependency_calls:
            missing_auth.append(f"{sorted(route.methods)} {route.path}")

    assert missing_auth == []
