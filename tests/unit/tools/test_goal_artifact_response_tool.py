from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from framework.goals.models import GoalRunData, GoalSnapshot
from tools.goals import artifact_response
from tools.goals.artifact_response import wait_for_artifact_response

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 22, 12, 0, 0)


def _snapshot(status: str = "in_progress", *, version: int = 4) -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Schedule the meeting",
            status=status,
            version=version,
            created_at=_now(),
            updated_at=_now(),
        )
    )


def _artifact(**overrides: Any) -> SimpleNamespace:
    data = {
        "id": "art_1",
        "conversation_id": "conv_1",
        "artifact_type": "draft_email",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


async def test_wait_for_artifact_response_records_goal_review_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_checkpoint = AsyncMock(return_value=_snapshot("waiting", version=5))
    monkeypatch.setattr(artifact_response.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(artifact_response.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(artifact_response.ArtifactService, "get_artifact", AsyncMock(return_value=_artifact()))

    response = await wait_for_artifact_response(
        artifact_id="art_1",
        summary="Review the email draft and send it or reply with edits.",
        conversation_id="conv_1",
        call_id="call_1",
    )

    record_checkpoint.assert_awaited_once()
    goal_id, checkpoint = record_checkpoint.await_args.args
    assert goal_id == "goal_1"
    assert checkpoint.expected_version == 4
    assert checkpoint.outcome == "ask_user"
    assert checkpoint.attention_marker_kind == "needs_review"
    assert checkpoint.status_message == "Review the email draft and send it or reply with edits."
    assert checkpoint.source_event_id == "artifact:art_1"
    assert checkpoint.metadata == {
        "waiting_on_artifact": {
            "artifact_id": "art_1",
            "artifact_type": "draft_email",
            "goal_version": 5,
            "summary": "Review the email draft and send it or reply with edits.",
        }
    }
    assert response == {
        "status": "waiting",
        "goal_id": "goal_1",
        "goal_version": 5,
        "artifact_id": "art_1",
        "artifact_type": "draft_email",
        "summary": "Review the email draft and send it or reply with edits.",
    }


async def test_wait_for_artifact_response_can_resolve_latest_artifact_by_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_checkpoint = AsyncMock(return_value=_snapshot("waiting", version=5))
    monkeypatch.setattr(artifact_response.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(artifact_response.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(artifact_response.ArtifactService, "get_artifact", AsyncMock())
    monkeypatch.setattr(
        artifact_response.ArtifactService,
        "get_artifacts_by_conversation",
        AsyncMock(
            return_value=[
                _artifact(id="art_1", artifact_type="draft_email", updated_at="2026-06-22T12:00:00"),
                _artifact(id="art_2", artifact_type="draft_email", updated_at="2026-06-22T12:01:00"),
                _artifact(id="art_3", artifact_type="report", updated_at="2026-06-22T12:02:00"),
            ]
        ),
    )

    response = await wait_for_artifact_response(
        artifact_type="draft_email",
        summary="Review the latest email draft.",
        conversation_id="conv_1",
        call_id="call_1",
    )

    artifact_response.ArtifactService.get_artifact.assert_not_awaited()
    artifact_response.ArtifactService.get_artifacts_by_conversation.assert_awaited_once_with("conv_1")
    _, checkpoint = record_checkpoint.await_args.args
    assert checkpoint.source_event_id == "artifact:art_2"
    assert checkpoint.metadata["waiting_on_artifact"]["artifact_id"] == "art_2"
    assert response["artifact_id"] == "art_2"


async def test_wait_for_artifact_response_requires_artifact_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_checkpoint = AsyncMock()
    monkeypatch.setattr(artifact_response.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(artifact_response.GoalService, "record_checkpoint", record_checkpoint)

    with pytest.raises(ToolError, match="artifact_id or artifact_type is required"):
        await wait_for_artifact_response(
            summary="Review the draft.",
            conversation_id="conv_1",
            call_id="call_1",
        )

    record_checkpoint.assert_not_awaited()


async def test_wait_for_artifact_response_rejects_artifact_from_other_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_checkpoint = AsyncMock()
    monkeypatch.setattr(artifact_response.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(artifact_response.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(
        artifact_response.ArtifactService,
        "get_artifact",
        AsyncMock(return_value=_artifact(conversation_id="conv_other")),
    )

    with pytest.raises(ToolError, match="was not found in this conversation"):
        await wait_for_artifact_response(
            artifact_id="art_1",
            summary="Review the draft.",
            conversation_id="conv_1",
            call_id="call_1",
        )

    record_checkpoint.assert_not_awaited()


async def test_wait_for_artifact_response_rejects_terminal_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_checkpoint = AsyncMock()
    get_artifact = AsyncMock()
    monkeypatch.setattr(
        artifact_response.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("completed"))
    )
    monkeypatch.setattr(artifact_response.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(artifact_response.ArtifactService, "get_artifact", get_artifact)

    with pytest.raises(ToolError, match="active goal is 'completed'"):
        await wait_for_artifact_response(
            artifact_id="art_1",
            summary="Review the draft.",
            conversation_id="conv_1",
            call_id="call_1",
        )

    get_artifact.assert_not_awaited()
    record_checkpoint.assert_not_awaited()


def test_wait_for_artifact_response_is_goal_mode_only() -> None:
    registered = wait_for_artifact_response.get()

    assert registered.name == "wait_for_artifact_response"
    assert registered.requires_approval() is False
    assert registered.runtime_visibility == "goal_mode"
