from __future__ import annotations

from fastapi.routing import APIRoute

from app.endpoints.execution import router as execution_router
from app.endpoints.system import router as system_router
from framework.middleware.auth0_middleware import get_current_principal


def _get_route(router, path: str) -> APIRoute:
    for route in router.routes:
        if isinstance(route, APIRoute) and route.path == path:
            return route
    raise AssertionError(f"Route not found: {path}")


def test_chat_route_uses_current_principal_dependency() -> None:
    route = _get_route(execution_router, "/agent/{id}/chat")
    dependency_calls = {dependency.call for dependency in route.dependant.dependencies}

    assert get_current_principal in dependency_calls


def test_agents_route_uses_current_principal_dependency() -> None:
    route = _get_route(system_router, "/agents")
    dependency_calls = {dependency.call for dependency in route.dependant.dependencies}

    assert get_current_principal in dependency_calls
