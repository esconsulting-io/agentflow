from __future__ import annotations

from fastapi.routing import APIRoute
import pytest

from agentflow_core.app.authorization import declared_policies
from agentflow_core.app.endpoints import direct_runs as direct_run_mod, internal_evals as _internal_evals
from agentflow_core.app.endpoints.agents import router as agents_router
from agentflow_core.app.endpoints.conversations import router as conversations_router
from agentflow_core.app.endpoints.execution import internal_router as evals_internal_router, router as execution_router
from agentflow_core.app.endpoints.llm import router as llm_router
from agentflow_core.app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE, MACHINE_CONVERSATIONS_SCOPE
from agentflow_core.app.endpoints.tenant_provisioning import router as tenant_provisioning_router
from agentflow_core.app.endpoints.tools import router as tools_router
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from tests.fixtures.principals import authenticated_principal_fixture


def _walk_dependants(dependant) -> list:
    """Every dependant below ``dependant``, looking through authorize() gates to the principal they wrap."""
    found = []
    for child in dependant.dependencies:
        found.append(child)
        found.extend(_walk_dependants(child))
    return found


def _get_route(router, path: str, method: str | None = None) -> APIRoute:
    for route in router.routes:
        if isinstance(route, APIRoute) and route.path == path and (method is None or method in route.methods):
            return route
    raise AssertionError(f"Route not found: {path}")


def _nested_dependencies(dependant):
    for dependency in dependant.dependencies:
        yield dependency
        yield from _nested_dependencies(dependency)


def test_chat_route_uses_current_principal_dependency() -> None:
    # The principal is resolved inside the route's authorize() policy dependency (SEC-2), one level down.
    route = _get_route(execution_router, "/agents/{agent_id}/chat")
    principal_dependencies = [
        dependency for dependency in _nested_dependencies(route.dependant) if dependency.call is get_current_principal
    ]

    assert [policy.id for policy in declared_policies(route.dependant)] == [
        f"user_or_machine_scope:{MACHINE_AGENT_CHAT_SCOPE}"
    ]
    assert len(principal_dependencies) == 1
    assert principal_dependencies[0].oauth_scopes == [MACHINE_AGENT_CHAT_SCOPE]


def test_llm_chat_route_uses_current_principal_dependency() -> None:
    # /llm/chat is a plain ephemeral completion; service backends (journey
    # orchestration, eval runners) call it with client-credentials machine
    # tokens, so it accepts machine principals like /agents/{agent_id}/chat does.
    # The route's user_or_machine_scope(agentflow:agent:chat) policy gates
    # machines; it authenticates through get_current_principal.
    route = _get_route(llm_router, "/llm/chat")
    dependency_calls = {dependency.call for dependency in _walk_dependants(route.dependant)}

    assert [policy.id for policy in declared_policies(route.dependant)] == [
        f"user_or_machine_scope:{MACHINE_AGENT_CHAT_SCOPE}"
    ]
    assert get_current_principal in dependency_calls
    assert get_current_user not in dependency_calls


def test_direct_run_routes_declare_agent_chat_scope() -> None:
    for path in (
        "/agents/{agent_id}/tools/{tool_id}/run",
        "/agents/{agent_id}/sub-agents/{sub_agent_id}/run",
    ):
        route = _get_route(execution_router, path, "POST")
        dependants = _walk_dependants(route.dependant)
        principal_dependencies = [dependency for dependency in dependants if dependency.call is get_current_principal]
        dependency_calls = {dependency.call for dependency in dependants}

        assert len(principal_dependencies) == 1
        assert principal_dependencies[0].oauth_scopes == [MACHINE_AGENT_CHAT_SCOPE]
        assert get_current_user not in dependency_calls


async def test_direct_subagent_rejects_machine_without_agent_chat_scope() -> None:
    request = direct_run_mod.SubAgentCallRequest(
        message="Run the specialist",
        message_id="message-1",
        stream=False,
    )
    machine_without_chat_scope = authenticated_principal_fixture(
        user_id="service-client",
        tenant_name="contoso",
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
    # /agents is a user-auth endpoint; m2m clients use /internal/evals/agents via the eval runner.
    route = _get_route(agents_router, "/agents", "GET")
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


@pytest.mark.parametrize("router", [agents_router, tools_router], ids=["agents", "tools"])
def test_control_plane_routes_require_current_user_dependency(router) -> None:
    missing_auth = []
    for route in router.routes:
        if not isinstance(route, APIRoute):
            continue
        dependency_calls = {dependency.call for dependency in route.dependant.dependencies}
        if get_current_user not in dependency_calls:
            missing_auth.append(f"{sorted(route.methods)} {route.path}")

    assert missing_auth == []
