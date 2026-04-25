"""Pydantic-level validation for the scheduled-task upsert request body.

Covers what used to live in `_normalize_required_text` /
`_normalize_schedule_kind` / cross-field branches inside
`_build_scheduled_task_input`, now declared on the request model itself.
"""

from __future__ import annotations

import pytest

from app.endpoints._artifact_scheduled_task import UpsertScheduledTaskFromArtifactRequest

pytestmark = [pytest.mark.unit]


def test_strips_and_uppercases_schedule_kind():
    body = UpsertScheduledTaskFromArtifactRequest(
        name="  Follow up  ",
        instructions="\nCheck health.\n",
        scheduleKind="recurring",
        schedule="0 9 * * 1-5",
        timezone="America/New_York",
    )
    assert body.name == "Follow up"
    assert body.instructions == "Check health."
    assert body.schedule_kind == "RECURRING"


def test_rejects_blank_name():
    with pytest.raises(ValueError, match="name"):
        UpsertScheduledTaskFromArtifactRequest(
            name="   ",
            instructions="ok",
            scheduleKind="ONCE",
            runAt="2026-04-25T12:00:00Z",
        )


def test_rejects_blank_instructions():
    with pytest.raises(ValueError, match="instructions"):
        UpsertScheduledTaskFromArtifactRequest(
            name="ok",
            instructions="",
            scheduleKind="ONCE",
            runAt="2026-04-25T12:00:00Z",
        )


def test_rejects_unknown_schedule_kind():
    with pytest.raises(ValueError, match="ONCE.*RECURRING"):
        UpsertScheduledTaskFromArtifactRequest(
            name="ok",
            instructions="ok",
            scheduleKind="WEEKLY",
        )


def test_once_requires_run_at():
    with pytest.raises(ValueError, match="runAt"):
        UpsertScheduledTaskFromArtifactRequest(
            name="ok",
            instructions="ok",
            scheduleKind="ONCE",
        )


def test_once_treats_blank_run_at_as_missing():
    with pytest.raises(ValueError, match="runAt"):
        UpsertScheduledTaskFromArtifactRequest(
            name="ok",
            instructions="ok",
            scheduleKind="ONCE",
            runAt="   ",
        )


def test_recurring_requires_schedule_and_timezone():
    with pytest.raises(ValueError, match="schedule"):
        UpsertScheduledTaskFromArtifactRequest(
            name="ok",
            instructions="ok",
            scheduleKind="RECURRING",
            timezone="America/New_York",
        )

    with pytest.raises(ValueError, match="timezone"):
        UpsertScheduledTaskFromArtifactRequest(
            name="ok",
            instructions="ok",
            scheduleKind="RECURRING",
            schedule="0 9 * * 1-5",
        )


def test_recurring_strips_optional_fields():
    body = UpsertScheduledTaskFromArtifactRequest(
        name="ok",
        instructions="ok",
        scheduleKind="RECURRING",
        schedule="  0 9 * * 1-5  ",
        timezone="  America/New_York  ",
    )
    assert body.schedule == "0 9 * * 1-5"
    assert body.timezone == "America/New_York"
