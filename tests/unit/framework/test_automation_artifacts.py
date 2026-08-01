from types import SimpleNamespace

import pytest

from framework.services import automation_artifacts


@pytest.mark.parametrize(
    ("operation", "display"),
    (
        ("create", "Automation created"),
        ("update", "Automation updated"),
        ("launch", "Automation launched"),
        ("pause", "Automation paused"),
        ("resume", "Automation resumed"),
        ("delete", "Automation deleted"),
        ("run_now", "Automation run queued"),
    ),
)
@pytest.mark.asyncio
async def test_automation_action_records_completed_copy(monkeypatch, operation, display):
    artifact = SimpleNamespace(id="art_automation_1", artifact_type="automation")
    recorded_events = ()

    async def update_content_state(**_kwargs):
        return artifact

    async def record_action_events(_artifact_id, _state, *, system_events):
        nonlocal recorded_events
        recorded_events = system_events
        return artifact

    monkeypatch.setattr(
        automation_artifacts.ArtifactService,
        "update_artifact_content_state_with_context",
        update_content_state,
    )
    monkeypatch.setattr(
        automation_artifacts.ArtifactService,
        "update_artifact_state_and_record_action_events",
        record_action_events,
    )

    await automation_artifacts.update_automation_artifact(
        artifact_id=artifact.id,
        call_id="call_1",
        operation=operation,
        automation={
            "journeyUuid": "journey_1",
            "name": "Morning review",
            "status": "DRAFT",
        },
    )

    [event] = recorded_events
    assert event["extra_metadata"]["trigger_display"] == display
    assert event["extra_metadata"]["artifact_action"] == operation
