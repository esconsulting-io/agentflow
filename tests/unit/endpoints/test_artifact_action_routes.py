from __future__ import annotations

import pytest

from app.endpoints import artifacts
from app.endpoints.artifact_action_routes import ARTIFACT_ACTION_ROUTES
from framework.artifacts.action_metadata import backend_action_route_metadata_for

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def test_artifact_action_route_registry_declares_specialized_action_families():
    route_paths = {
        (route.artifact_type, route.action_names, route.method, route.path) for route in ARTIFACT_ACTION_ROUTES
    }

    assert route_paths == {
        ("podcast_episode", ("regenerate",), "POST", "/{artifact_id}/podcast-episode/regenerate"),
    }


def test_artifacts_router_registers_declarative_action_routes():
    registered_paths = {
        route.path for route in artifacts.router.routes if any(method in route.methods for method in {"POST", "DELETE"})
    }

    assert "/artifacts/{artifact_id}/automation" not in registered_paths
    assert "/artifacts/{artifact_id}/crm-change/apply" not in registered_paths
    assert "/artifacts/{artifact_id}/crm-batch-change/apply" not in registered_paths
    assert "/artifacts/{artifact_id}/custom-field/create" not in registered_paths
    assert "/artifacts/{artifact_id}/review/discard" not in registered_paths
    assert "/artifacts/{artifact_id}/podcast-episode/regenerate" in registered_paths


def test_backend_action_route_metadata_drives_registered_routes():
    registered: dict[str, dict[str, dict[str, str]]] = {}
    for route in ARTIFACT_ACTION_ROUTES:
        for action_name in route.action_names:
            registered.setdefault(route.artifact_type, {})[action_name] = {
                "method": route.method,
                "path": f"/artifacts{route.path}",
            }

    for artifact_type, routes in registered.items():
        metadata = backend_action_route_metadata_for(artifact_type)
        assert set(routes).issubset(metadata)
        for action_name, route in routes.items():
            assert metadata[action_name]["method"] == route["method"]
            assert metadata[action_name]["path"] == route["path"]


def test_backend_action_route_metadata_isolated_from_caller_mutation():
    metadata = backend_action_route_metadata_for("podcast_episode")
    metadata["regenerate"]["path"] = "MUTATED"

    assert (
        backend_action_route_metadata_for("podcast_episode")["regenerate"]["path"]
        == "/artifacts/{artifact_id}/podcast-episode/regenerate"
    )
