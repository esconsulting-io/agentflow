from __future__ import annotations

from fastapi.routing import APIRoute

from app.endpoints.execution import router as execution_router
from app.endpoints.llm import router as llm_router
from app.endpoints.management import router as management_router
from app.endpoints.meta import router as meta_router
from app.endpoints.subagents import router as subagents_router
from app.endpoints.tenant_provisioning import router as tenant_provisioning_router
from app.middleware.auth0_middleware import get_current_principal, get_current_user


def _get_route(router, path: str) -> APIRoute:
    for route in router.routes:
        if isinstance(route, APIRoute) and route.path == path:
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


def test_direct_tool_route_uses_current_principal_dependency() -> None:
    route = _get_route(execution_router, "/agent/{id}/tools/{tool_id}/run")
    dependency_calls = {dependency.call for dependency in route.dependant.dependencies}

    assert get_current_principal in dependency_calls
    assert get_current_user not in dependency_calls


def test_agents_route_uses_current_user_dependency() -> None:
    # /agents is mounted via meta_router (W2.9-era URL consolidation);
    # it's a user-auth endpoint — m2m clients use /internal/evals/agents
    # via the eval runner, not /api/v1/agents.
    route = _get_route(meta_router, "/agents")
    dependency_calls = {dependency.call for dependency in route.dependant.dependencies}

    assert get_current_user in dependency_calls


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


def test_management_routes_require_current_user_dependency() -> None:
    missing_auth = []
    for route in management_router.routes:
        if not isinstance(route, APIRoute):
            continue
        dependency_calls = {dependency.call for dependency in route.dependant.dependencies}
        if get_current_user not in dependency_calls:
            missing_auth.append(f"{sorted(route.methods)} {route.path}")

    assert missing_auth == []
