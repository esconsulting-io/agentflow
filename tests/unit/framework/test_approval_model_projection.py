"""Approval audit identities must not be forwarded as tool results to models."""

import pytest

from framework.models.executable import Event, EventType
from framework.services.executable_approval import approval_terminal_payload_from_event

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("event_type", "outcome"),
    [
        (EventType.APPROVAL_DENIED, "approval_denied"),
        (EventType.APPROVAL_TIMEOUT, "approval_timeout"),
        (EventType.APPROVAL_CANCELLED, "user_stopped"),
    ],
)
def test_terminal_approval_projects_outcome_without_audit_identity(event_type, outcome):
    event = Event(
        type=event_type,
        call_id="tool_call_1",
        content={
            "id": "approval_1",
            "tool_name": "update_tasks",
            "approver": "audit-owner",
            "reason": "Do not change this task",
        },
    )

    assert approval_terminal_payload_from_event(event) == {
        "executed": False,
        "terminal_outcome": outcome,
        "approval_request_id": "approval_1",
        "tool_name": "update_tasks",
        "reason": "Do not change this task",
    }
    assert event.interaction_content["approver"] == "audit-owner"
