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
        ("crm_batch_change", ("apply",), "POST", "/{artifact_id}/crm-batch-change/apply"),
        ("crm_batch_change", ("discard",), "POST", "/{artifact_id}/review/discard"),
        ("crm_change", ("apply",), "POST", "/{artifact_id}/crm-change/apply"),
        ("crm_change", ("discard",), "POST", "/{artifact_id}/review/discard"),
        ("draft_custom_field", ("create",), "POST", "/{artifact_id}/custom-field/create"),
        ("draft_meeting_invite", ("schedule",), "POST", "/{artifact_id}/schedule-meeting"),
        ("automation", ("update",), "POST", "/{artifact_id}/automation"),
        ("automation", ("launch",), "POST", "/{artifact_id}/automation/launch"),
        ("automation", ("pause",), "POST", "/{artifact_id}/automation/pause"),
        ("automation", ("resume",), "POST", "/{artifact_id}/automation/resume"),
        ("automation", ("run_now",), "POST", "/{artifact_id}/automation/run-now"),
        ("automation", ("delete",), "DELETE", "/{artifact_id}/automation"),
        ("podcast_episode", ("regenerate",), "POST", "/{artifact_id}/podcast-episode/regenerate"),
    }


def test_artifacts_router_registers_declarative_action_routes():
    registered_paths = {
        route.path for route in artifacts.router.routes if any(method in route.methods for method in {"POST", "DELETE"})
    }

    assert "/artifacts/{artifact_id}/automation" in registered_paths
    assert "/artifacts/{artifact_id}/crm-change/apply" in registered_paths
    assert "/artifacts/{artifact_id}/crm-batch-change/apply" in registered_paths
    assert "/artifacts/{artifact_id}/custom-field/create" in registered_paths
    assert "/artifacts/{artifact_id}/review/discard" in registered_paths
    assert "/artifacts/{artifact_id}/schedule-meeting" in registered_paths
    assert "/artifacts/{artifact_id}/automation/launch" in registered_paths
    assert "/artifacts/{artifact_id}/automation/pause" in registered_paths
    assert "/artifacts/{artifact_id}/automation/resume" in registered_paths
    assert "/artifacts/{artifact_id}/automation/run-now" in registered_paths
    assert "/artifacts/{artifact_id}/podcast-episode/regenerate" in registered_paths


def test_artifacts_router_registers_shared_discard_route_once():
    discard_routes = [
        route
        for route in artifacts.router.routes
        if route.path == "/artifacts/{artifact_id}/review/discard" and "POST" in route.methods
    ]

    assert len(discard_routes) == 1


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

    assert (
        backend_action_route_metadata_for("automation")["pause"]["path"] == "/artifacts/{artifact_id}/automation/pause"
    )
    assert (
        backend_action_route_metadata_for("automation")["resume"]["path"]
        == "/artifacts/{artifact_id}/automation/resume"
    )
    assert (
        backend_action_route_metadata_for("draft_custom_field")["discard"]["path"]
        == "/artifacts/{artifact_id}/review/discard"
    )
    assert (
        backend_action_route_metadata_for("crm_batch_change")["discard"]["path"]
        == "/artifacts/{artifact_id}/review/discard"
    )


def test_backend_action_route_metadata_isolated_from_caller_mutation():
    metadata = backend_action_route_metadata_for("automation")
    metadata["pause"]["path"] = "MUTATED"

    assert (
        backend_action_route_metadata_for("automation")["pause"]["path"] == "/artifacts/{artifact_id}/automation/pause"
    )
