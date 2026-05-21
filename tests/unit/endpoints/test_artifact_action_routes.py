from __future__ import annotations

import pytest

from app.endpoints import artifacts
from app.endpoints.artifact_action_routes import ARTIFACT_ACTION_ROUTES

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def test_artifact_action_route_registry_declares_specialized_action_families():
    route_paths = {(route.method, route.path) for route in ARTIFACT_ACTION_ROUTES}

    assert route_paths == {
        ("POST", "/{artifact_id}/scheduled-task"),
        ("POST", "/{artifact_id}/scheduled-task/active"),
        ("DELETE", "/{artifact_id}/scheduled-task"),
        ("POST", "/{artifact_id}/agent-automation"),
        ("POST", "/{artifact_id}/agent-automation/active"),
        ("DELETE", "/{artifact_id}/agent-automation"),
        ("POST", "/{artifact_id}/podcast-episode/regenerate"),
    }


def test_artifacts_router_registers_declarative_action_routes():
    registered_paths = {
        route.path for route in artifacts.router.routes if any(method in route.methods for method in {"POST", "DELETE"})
    }

    assert "/artifacts/{artifact_id}/scheduled-task" in registered_paths
    assert "/artifacts/{artifact_id}/agent-automation" in registered_paths
    assert "/artifacts/{artifact_id}/agent-automation/active" in registered_paths
    assert "/artifacts/{artifact_id}/podcast-episode/regenerate" in registered_paths
