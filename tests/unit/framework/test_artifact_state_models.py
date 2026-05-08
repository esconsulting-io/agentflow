from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.artifacts import ArtifactStateValidationError, normalize_artifact_state
from framework.artifacts.defaults import load_artifact_defaults
from framework.artifacts.state_models import DraftAgentAutomationState

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]

load_artifact_defaults()


def test_draft_agent_automation_state_accepts_current_contract():
    state = DraftAgentAutomationState.model_validate(
        {
            "automation_id": "journey_123",
            "trigger_id": "trigger_123",
            "status": "active",
            "active": True,
            "backend_status": "ACTIVE",
        }
    )

    assert state.automation_id == "journey_123"
    assert state.trigger_id == "trigger_123"
    assert state.status == "active"
    assert state.backend_status == "ACTIVE"


def test_draft_agent_automation_state_builds_transition_delta_from_adapter_record():
    record = SimpleNamespace(
        automation_id="journey_123",
        active=False,
        trigger_id="trigger_123",
        next_run_at=None,
        route="/agentic-playbooks/journey_123",
        backend_status="ACTIVE",
        active_version=3,
    )

    state = DraftAgentAutomationState.from_record(record)

    assert state.to_delta() == {
        "automation_id": "journey_123",
        "status": "paused",
        "automation_created": True,
        "automation_creating": False,
        "automation_creating_at": None,
        "automation_create_failed_at": None,
        "deleted": False,
        "active": False,
        "trigger_id": "trigger_123",
        "next_run_at": None,
        "route": "/agentic-playbooks/journey_123",
        "backend_status": "ACTIVE",
        "active_version": 3,
    }


def test_normalize_artifact_state_applies_registered_state_schema():
    normalized = normalize_artifact_state(
        "draft_agent_automation",
        {
            "automation_id": "journey_123",
            "trigger_id": "trigger_123",
            "status": "active",
            "active": True,
            "backend_status": "ACTIVE",
        },
    )

    assert normalized["automation_id"] == "journey_123"
    assert normalized["trigger_id"] == "trigger_123"
    assert normalized["status"] == "active"
    assert normalized["active"] is True
    assert normalized["backend_status"] == "ACTIVE"


def test_normalize_artifact_state_rejects_unknown_state_fields():
    with pytest.raises(ArtifactStateValidationError) as exc_info:
        normalize_artifact_state("draft_agent_automation", {"frontend_panel_width": "wide"})

    assert exc_info.value.type_name == "draft_agent_automation"
    assert exc_info.value.errors[0]["loc"] == ("frontend_panel_width",)


def test_normalize_artifact_state_raises_typed_validation_error():
    with pytest.raises(ArtifactStateValidationError) as exc_info:
        normalize_artifact_state("draft_agent_automation", {"status": ["not-a-status"]})

    assert exc_info.value.type_name == "draft_agent_automation"
    assert exc_info.value.errors[0]["loc"] == ("status",)
