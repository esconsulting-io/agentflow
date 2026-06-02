"""Pydantic-level validation for the scheduled-task upsert request body."""

from __future__ import annotations

import pytest

from app.endpoints import _artifact_scheduled_task
from app.endpoints._artifact_scheduled_task import (
    UpsertScheduledTaskFromArtifactRequest,
    _scheduled_task_backend_payload,
    _scheduled_task_state_update,
)

pytestmark = [pytest.mark.unit]


def test_requires_exact_uppercase_schedule_kind_and_rejects_padded_fields():
    with pytest.raises(ValueError, match="name.*whitespace"):
        UpsertScheduledTaskFromArtifactRequest(
            name="  Follow up  ",
            instructions="Check health.",
            scheduleKind="RECURRING",
            schedule="0 9 * * 1-5",
            timezone="America/New_York",
        )

    with pytest.raises(ValueError, match="instructions.*whitespace"):
        UpsertScheduledTaskFromArtifactRequest(
            name="Follow up",
            instructions="\nCheck health.\n",
            scheduleKind="RECURRING",
            schedule="0 9 * * 1-5",
            timezone="America/New_York",
        )

    with pytest.raises(ValueError, match="schedule.*whitespace"):
        UpsertScheduledTaskFromArtifactRequest(
            name="Follow up",
            instructions="Check health.",
            scheduleKind="RECURRING",
            schedule="  0 9 * * 1-5  ",
            timezone="America/New_York",
        )

    with pytest.raises(ValueError, match="timezone.*whitespace"):
        UpsertScheduledTaskFromArtifactRequest(
            name="Follow up",
            instructions="Check health.",
            scheduleKind="RECURRING",
            schedule="0 9 * * 1-5",
            timezone="  America/New_York  ",
        )

    body = UpsertScheduledTaskFromArtifactRequest(
        name="Follow up",
        instructions="Check health.",
        scheduleKind="RECURRING",
        schedule="0 9 * * 1-5",
        timezone="America/New_York",
    )
    assert body.name == "Follow up"
    assert body.instructions == "Check health."
    assert body.schedule_kind == "RECURRING"
    assert body.schedule == "0 9 * * 1-5"
    assert body.timezone == "America/New_York"

    with pytest.raises(ValueError, match="ONCE.*RECURRING"):
        UpsertScheduledTaskFromArtifactRequest(
            name="Follow up",
            instructions="Check health.",
            scheduleKind="recurring",
            schedule="0 9 * * 1-5",
            timezone="America/New_York",
        )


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


def test_scheduled_task_backend_allows_empty_display_error_without_losing_state_update():
    payload = _scheduled_task_backend_payload(
        {
            "uuid": "sched_123",
            "active": False,
            "lastError": "",
            "updatedAt": "2026-03-07T12:00:00Z",
        }
    )

    assert _scheduled_task_state_update(payload)["last_error"] == ""


async def test_scheduled_task_failed_save_cleanup_is_best_effort(monkeypatch: pytest.MonkeyPatch):
    async def _raise_persistence_error(*_args: object, **_kwargs: object):
        raise ValueError("database write failed")

    monkeypatch.setattr(
        _artifact_scheduled_task.ArtifactService,
        "update_artifact_state_if_matches",
        _raise_persistence_error,
    )

    await _artifact_scheduled_task._mark_save_failed(
        "art_sched_cleanup",
        "2026-03-07T12:00:00+00:00",
        None,
    )


def test_once_rejects_blank_padded_or_timezone_less_run_at():
    for run_at in ("   ", " 2026-04-25T12:00:00Z", "2026-04-25T12:00:00Z ", "2026-04-25T12:00:00"):
        with pytest.raises(ValueError, match="run"):
            UpsertScheduledTaskFromArtifactRequest(
                name="ok",
                instructions="ok",
                scheduleKind="ONCE",
                runAt=run_at,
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


def test_recurring_rejects_blank_padded_or_unknown_timezone():
    for payload in (
        {"schedule": "   ", "timezone": "America/New_York"},
        {"schedule": " 0 9 * * 1-5", "timezone": "America/New_York"},
        {"schedule": "0 9 * * 1-5", "timezone": " America/New_York"},
        {"schedule": "0 9 * * 1-5", "timezone": "Mars/Base"},
    ):
        with pytest.raises(ValueError):
            UpsertScheduledTaskFromArtifactRequest(
                name="ok",
                instructions="ok",
                scheduleKind="RECURRING",
                **payload,
            )


def test_rejects_string_boolean_active():
    with pytest.raises(ValueError, match="active"):
        UpsertScheduledTaskFromArtifactRequest(
            name="ok",
            instructions="ok",
            scheduleKind="ONCE",
            runAt="2026-04-25T12:00:00Z",
            active="true",
        )


def test_rejects_extra_fields():
    with pytest.raises(ValueError, match="extra_forbidden"):
        UpsertScheduledTaskFromArtifactRequest(
            name="ok",
            instructions="ok",
            scheduleKind="ONCE",
            runAt="2026-04-25T12:00:00Z",
            unexpected=True,
        )
