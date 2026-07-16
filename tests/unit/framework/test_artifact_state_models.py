from __future__ import annotations

import pytest

from framework.artifacts import ArtifactStateValidationError, normalize_artifact_state
from framework.artifacts.defaults import load_artifact_defaults
from framework.artifacts.state_models import AutomationArtifactState

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]

load_artifact_defaults()


def test_automation_artifact_state_accepts_current_contract():
    state = AutomationArtifactState.model_validate(
        {
            "last_operation": "pause",
            "last_operation_at": "2026-06-05T12:00:00+00:00",
            "launched": False,
            "paused": True,
            "deleted": False,
            "sync_status": "synced",
            "last_error": None,
        }
    )

    assert state.last_operation == "pause"
    assert state.paused is True
    assert state.sync_status == "synced"


def test_automation_artifact_state_rejects_loose_values():
    for state in (
        {"last_operation": " pause"},
        {"last_operation_at": "2026-06-05T12:00:00+00:00 "},
        {"launched": "true"},
        {"paused": 0},
        {"sync_status": "done"},
    ):
        with pytest.raises(ValueError):
            AutomationArtifactState.model_validate(state)


def test_automation_artifact_state_persists_blank_last_error_as_none():
    for blank in ("", "   ", "\t\n "):
        state = AutomationArtifactState.model_validate({"last_error": blank})
        assert state.last_error is None


def test_automation_artifact_state_preserves_padded_last_error_text():
    state = AutomationArtifactState.model_validate({"last_error": " timeout "})
    assert state.last_error == " timeout "


def test_normalize_artifact_state_persists_error_state_with_blank_last_error():
    normalized = normalize_artifact_state(
        "automation",
        {
            "last_operation": "create",
            "launched": False,
            "paused": False,
            "deleted": False,
            "sync_status": "error",
            "last_error": "",
        },
    )

    assert normalized["sync_status"] == "error"
    assert normalized["last_error"] is None


def test_normalize_artifact_state_applies_registered_automation_state_schema():
    normalized = normalize_artifact_state(
        "automation",
        {
            "last_operation": "launch",
            "launched": True,
            "paused": False,
            "deleted": False,
            "sync_status": "synced",
        },
    )

    assert normalized["last_operation"] == "launch"
    assert normalized["launched"] is True
    assert normalized["sync_status"] == "synced"


def test_normalize_artifact_state_rejects_unknown_automation_state_fields():
    with pytest.raises(ArtifactStateValidationError) as exc_info:
        normalize_artifact_state("automation", {"frontend_panel_width": "wide"})

    assert exc_info.value.type_name == "automation"
    assert exc_info.value.errors[0]["loc"] == ("frontend_panel_width",)


def test_normalize_artifact_state_raises_typed_automation_validation_error():
    with pytest.raises(ArtifactStateValidationError) as exc_info:
        normalize_artifact_state("automation", {"last_operation": " padded"})

    assert exc_info.value.type_name == "automation"
    assert exc_info.value.errors[0]["loc"] == ("last_operation",)


def test_draft_skill_state_accepts_stream_completion():
    normalized = normalize_artifact_state("draft_skill", {"stream_status": "complete"})

    assert normalized["stream_status"] == "complete"


def test_draft_artifact_renderer_state_accepts_pull_request_submission():
    normalized = normalize_artifact_state(
        "draft_artifact_renderer",
        {
            "submitted": True,
            "submitted_at": "2026-07-15T12:00:00+00:00",
            "pull_request_url": "https://github.com/SynclyUS/snc-spa/pull/123",
        },
    )

    assert normalized["submitted"] is True
    assert normalized["pull_request_url"] == "https://github.com/SynclyUS/snc-spa/pull/123"
