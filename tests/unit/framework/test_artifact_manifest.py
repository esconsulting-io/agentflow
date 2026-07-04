from __future__ import annotations

import pytest

from framework.artifacts import EventAction, artifact
from framework.artifacts.defaults import _DEFAULTS
from framework.artifacts.manifest import artifact_manifest, artifact_manifests
from framework.artifacts.specs import _EVENT_ACTIONS, _EVENT_FOLLOW_UP_ACTIONS
from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _teardown(type_name: str) -> None:
    _DEFAULTS.pop(type_name, None)
    _SUMMARIZERS.pop(type_name, None)
    _STRICT_TYPES.discard(type_name)
    _EVENT_ACTIONS.pop(type_name, None)
    _EVENT_FOLLOW_UP_ACTIONS.pop(type_name, None)


def test_automation_manifest_exposes_backend_actions_and_state_schema():
    manifest = artifact_manifest("automation")

    assert manifest is not None
    assert manifest["type"] == "automation"
    assert manifest["display"] == "Automation"
    assert manifest["actions"] == ["update", "launch", "pause", "resume", "delete", "run_now"]
    assert set(manifest["action_metadata"]) == set(manifest["actions"])
    assert manifest["action_metadata"]["update"] == {
        "route": "backend",
        "triggers_follow_up": False,
        "method": "POST",
        "path": "/artifacts/{artifact_id}/automation",
    }
    assert manifest["preview"] is True
    assert manifest["routes"]["backend"] == {
        "update": {"method": "POST", "path": "/artifacts/{artifact_id}/automation"},
        "launch": {"method": "POST", "path": "/artifacts/{artifact_id}/automation/launch"},
        "pause": {"method": "POST", "path": "/artifacts/{artifact_id}/automation/pause"},
        "resume": {"method": "POST", "path": "/artifacts/{artifact_id}/automation/resume"},
        "delete": {"method": "DELETE", "path": "/artifacts/{artifact_id}/automation"},
        "run_now": {"method": "POST", "path": "/artifacts/{artifact_id}/automation/run-now"},
    }
    assert manifest["state"]["properties"]["last_operation"]["anyOf"][0]["type"] == "string"
    assert set(manifest["state"]["properties"]["sync_status"]["enum"]) == {"unknown", "syncing", "synced", "error"}


def test_artifact_manifests_include_registered_artifacts():
    manifests = {manifest["type"]: manifest for manifest in artifact_manifests()}

    assert "automation" in manifests
    assert "draft_agent_automation" not in manifests
    assert "draft_scheduled_task" not in manifests


def test_warehouse_query_result_manifest_exposes_downloaded_action():
    manifest = artifact_manifest("warehouse_query_result")

    assert manifest is not None
    assert manifest["type"] == "warehouse_query_result"
    assert manifest["actions"] == ["downloaded"]
    assert manifest["action_metadata"]["downloaded"] == {"route": "state", "triggers_follow_up": False}
    assert manifest["routes"]["state"] is True
    assert manifest["preview"] is True


def test_manifest_exposes_event_action_follow_up_metadata():
    type_name = "test_follow_up_manifest"
    try:

        @artifact(
            description="Test fixture artifact.",
            artifact_type=type_name,
            label="Follow Up Test",
            actions={
                "choice_selected": EventAction(triggers_follow_up=True),
                "field_changed": EventAction(),
            },
        )
        def summarize(content):
            return {}

        manifest = artifact_manifest(type_name)

        assert manifest is not None
        assert manifest["actions"] == ["choice_selected", "field_changed"]
        assert manifest["action_metadata"] == {
            "choice_selected": {"route": "event", "triggers_follow_up": True},
            "field_changed": {"route": "event", "triggers_follow_up": False},
        }
    finally:
        _teardown(type_name)
