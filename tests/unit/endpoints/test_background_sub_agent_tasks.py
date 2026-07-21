from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import batches

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_list_background_sub_agent_tasks_projects_durable_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    async def _list_jobs(**kwargs):
        captured.update(kwargs)
        now = datetime.now(timezone.utc)
        return (
            [
                {
                    "id": "sub_agent_call_123",
                    "created_by_user_id": "auth0|user",
                    "status": "processing",
                    "total_items": 1,
                    "processed_items": 0,
                    "created_at": datetime(2026, 6, 20, 12, tzinfo=timezone.utc),
                    "started_at": datetime(2026, 6, 20, 12, 1, tzinfo=timezone.utc),
                    "completed_at": None,
                    "error": None,
                    "metadata": {
                        "operation": "sub_agent_async",
                        "tenant_id": "tenant-a",
                        "processing_lease_at": now.isoformat(),
                        "config": {
                            "agent_id": "agent-parent",
                            "conversation_id": "conv-123",
                            "message_id": "msg-123",
                            "tool_call_id": "call-123",
                            "tool_name": "DefaultSubAgent",
                            "display_name": "Implementation reviewer",
                            "display_icon": "cpu_chip",
                            "display_icon_color": "purple",
                            "parent_call_id": "parent-call",
                            "root_call_id": "root-call",
                        },
                    },
                }
            ],
            1,
        )

    monkeypatch.setattr(batches, "list_jobs", _list_jobs)

    list_markers = AsyncMock(
        return_value=[
            SimpleNamespace(
                id="cm_approval",
                kind="needs_approval",
                source_id="approval-1",
                value={
                    "job_id": "sub_agent_call_123",
                    "call_id": "call-123",
                    "parent_call_id": "parent-call",
                    "root_call_id": "root-call",
                },
                created_at=datetime(2026, 6, 20, 12, 2, tzinfo=timezone.utc),
                updated_at=datetime(2026, 6, 20, 12, 3, tzinfo=timezone.utc),
            )
        ]
    )
    monkeypatch.setattr(batches.ConversationService, "list_markers_for_conversations", list_markers)

    response = await batches.list_background_sub_agent_tasks(
        conversation_id="conv-123",
        offset=0,
        limit=100,
        current_user=SimpleNamespace(user_id="auth0|user", tenant_name="tenant-a"),
    )

    assert captured["user_id"] == "auth0|user"
    assert captured["tenant_id"] == "tenant-a"
    assert captured["operation"] == "sub_agent_async"
    assert captured["conversation_id"] == "conv-123"
    assert response.total == 1
    assert response.has_more is False
    task = response.tasks[0]
    assert task.kind == "background_sub_agent"
    assert task.task_id == "sub_agent_call_123"
    assert task.status == "waiting_for_approval"
    assert task.raw_status == "processing"
    assert task.blocked_on is not None
    assert task.blocked_on.kind == "approval"
    assert task.blocked_on.marker_id == "cm_approval"
    assert task.tool_call_id == "call-123"
    assert task.tool_name == "DefaultSubAgent"
    assert task.display_name == "Implementation reviewer"
    assert task.display_icon == "cpu_chip"
    assert task.display_icon_color == "purple"
    assert task.conversation_id == "conv-123"
    assert task.last_activity_at is not None
    assert task.stale is False
    list_markers.assert_awaited_once_with(
        ["conv-123"],
        user_id="auth0|user",
        state="active",
        limit_per_conversation=200,
    )


async def test_list_background_sub_agent_tasks_bulk_loads_distinct_conversations_and_associates_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(timezone.utc)
    shared_conversation_id = "conv-shared"
    other_conversation_id = "conv-other"
    missing_conversation_id = "conv-without-markers"
    jobs = [
        {
            "id": "job-shared-approval",
            "status": "processing",
            "created_at": now,
            "started_at": now,
            "metadata": {
                "processing_lease_at": now.isoformat(),
                "config": {"conversation_id": shared_conversation_id},
            },
        },
        {
            "id": "job-shared-reply",
            "status": "processing",
            "created_at": now,
            "started_at": now,
            "metadata": {
                "processing_lease_at": now.isoformat(),
                "config": {"conversation_id": shared_conversation_id},
            },
        },
        {
            "id": "job-other",
            "status": "processing",
            "created_at": now,
            "started_at": now,
            "metadata": {
                "processing_lease_at": now.isoformat(),
                "config": {"conversation_id": other_conversation_id},
            },
        },
        {
            "id": "job-without-marker",
            "status": "queued",
            "created_at": now,
            "started_at": None,
            "metadata": {"config": {"conversation_id": missing_conversation_id}},
        },
    ]
    monkeypatch.setattr(batches, "list_jobs", AsyncMock(return_value=(jobs, 9)))
    list_markers = AsyncMock(
        return_value=[
            SimpleNamespace(
                id="cm-reply-newer",
                conversation_id=shared_conversation_id,
                kind="needs_reply",
                source_id="question-newer",
                value={"job_id": "job-shared-approval"},
                created_at=now,
                updated_at=now,
            ),
            SimpleNamespace(
                id="cm-approval",
                conversation_id=shared_conversation_id,
                kind="needs_approval",
                source_id="approval",
                value={"job_id": "job-shared-approval"},
                created_at=now,
                updated_at=now,
            ),
            SimpleNamespace(
                id="cm-reply",
                conversation_id=shared_conversation_id,
                kind="needs_reply",
                source_id="question",
                value={"job_id": "job-shared-reply"},
                created_at=now,
                updated_at=now,
            ),
            SimpleNamespace(
                id="cm-other",
                conversation_id=other_conversation_id,
                kind="needs_reply",
                source_id="question-other",
                value={"job_id": "job-other"},
                created_at=now,
                updated_at=now,
            ),
        ]
    )
    monkeypatch.setattr(batches.ConversationService, "list_markers_for_conversations", list_markers)

    response = await batches.list_background_sub_agent_tasks(
        conversation_id=None,
        offset=2,
        limit=4,
        current_user=SimpleNamespace(user_id="auth0|viewer", tenant_name="tenant-a"),
    )

    list_markers.assert_awaited_once_with(
        sorted([shared_conversation_id, other_conversation_id, missing_conversation_id]),
        user_id="auth0|viewer",
        state="active",
        limit_per_conversation=200,
    )
    assert [task.status for task in response.tasks] == [
        "waiting_for_approval",
        "waiting_for_parent",
        "waiting_for_parent",
        "queued",
    ]
    assert response.tasks[0].blocked_on is not None
    assert response.tasks[0].blocked_on.marker_id == "cm-approval"
    assert response.tasks[3].blocked_on is None
    assert response.total == 9
    assert response.next_offset == 6


async def test_list_background_sub_agent_tasks_survives_bulk_marker_read_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(timezone.utc)
    job = {
        "id": "job-marker-read-failure",
        "status": "processing",
        "created_at": now,
        "started_at": now,
        "metadata": {
            "processing_lease_at": now.isoformat(),
            "config": {"conversation_id": "conv-marker-read-failure"},
        },
    }
    monkeypatch.setattr(batches, "list_jobs", AsyncMock(return_value=([job], 1)))
    list_markers = AsyncMock(side_effect=RuntimeError("marker store unavailable"))
    monkeypatch.setattr(batches.ConversationService, "list_markers_for_conversations", list_markers)

    response = await batches.list_background_sub_agent_tasks(
        conversation_id=None,
        offset=0,
        limit=100,
        current_user=SimpleNamespace(user_id="auth0|viewer", tenant_name="tenant-a"),
    )

    assert response.total == 1
    assert response.tasks[0].status == "running"
    assert response.tasks[0].blocked_on is None


async def test_background_sub_agent_task_projection_marks_stale_processing_job() -> None:
    task = batches._to_sub_agent_task_projection(
        {
            "id": "sub_agent_call_stale",
            "created_by_user_id": "auth0|user",
            "status": "processing",
            "created_at": datetime(2026, 6, 20, 12, tzinfo=timezone.utc),
            "started_at": datetime(2026, 6, 20, 12, 1, tzinfo=timezone.utc),
            "completed_at": None,
            "error": None,
            "metadata": {
                "operation": "sub_agent_async",
                "processing_lease_at": datetime(2020, 1, 1, tzinfo=timezone.utc).isoformat(),
                "config": {
                    "conversation_id": "conv-123",
                    "tool_call_id": "call-123",
                    "tool_name": "ResearchAgent",
                },
            },
        }
    )

    assert task.status == "stale"
    assert task.stale is True
    assert task.heartbeat_age_seconds is not None
    assert task.heartbeat_age_seconds > batches.BACKGROUND_SUB_AGENT_STALE_AFTER_SECONDS


async def test_background_sub_agent_task_projection_lets_blocker_override_queued_status() -> None:
    task = batches._to_sub_agent_task_projection(
        {
            "id": "sub_agent_call_waiting",
            "created_by_user_id": "auth0|user",
            "status": "queued",
            "created_at": datetime(2026, 6, 20, 12, tzinfo=timezone.utc),
            "started_at": None,
            "completed_at": None,
            "error": None,
            "metadata": {
                "operation": "sub_agent_async",
                "config": {
                    "conversation_id": "conv-123",
                    "tool_call_id": "call-123",
                    "tool_name": "ResearchAgent",
                },
            },
        },
        active_marker=SimpleNamespace(
            id="cm_reply",
            kind="needs_reply",
            source_id="question-1",
            value={"job_id": "sub_agent_call_waiting"},
            created_at=datetime(2026, 6, 20, 12, 2, tzinfo=timezone.utc),
            updated_at=datetime(2026, 6, 20, 12, 3, tzinfo=timezone.utc),
        ),
    )

    assert task.status == "waiting_for_parent"
    assert task.blocked_on is not None
    assert task.blocked_on.kind == "parent_reply"


async def test_list_background_sub_agent_tasks_rejects_whitespace_conversation_id() -> None:
    with pytest.raises(Exception) as exc_info:
        await batches.list_background_sub_agent_tasks(
            conversation_id=" conv-123",
            offset=0,
            limit=100,
            current_user=SimpleNamespace(user_id="auth0|user", tenant_name="tenant-a"),
        )

    assert getattr(exc_info.value, "status_code", None) == 400
