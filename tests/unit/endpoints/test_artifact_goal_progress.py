from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from app.endpoints import _artifact_action_helpers as action_helpers, artifacts
from framework.artifacts import follow_up
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from framework.plugins.contracts import ScopeRef
from framework.services.outbox_handlers import (
    HANDLER_ARTIFACT_ACTION_FOLLOW_UP,
    HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
)

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _snapshot(status: str = "in_progress", *, extra_metadata: dict | None = None) -> GoalSnapshot:
    now = datetime(2026, 6, 22, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book a meeting with Sam",
            status=status,
            version=3,
            extra_metadata=(
                {"waiting_on_artifact": {"artifact_id": "art_1", "goal_version": 3}}
                if extra_metadata is None
                else extra_metadata
            ),
            created_by_user_id="auth0|user_1",
            created_at=now,
            updated_at=now,
        ),
        criteria=[],
    )


async def test_artifact_action_wakes_active_goal_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    run_goal_progress = AsyncMock()
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="xplor", scope_type="account", scope_id="account-a"),)
        )
    )
    monkeypatch.setattr(follow_up.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(follow_up, "run_goal_progress_follow_up", run_goal_progress)

    await follow_up.trigger_goal_progress_after_artifact_action(
        conversation_id="conv_1",
        artifact_action_part_id="ctx_action_art_1_sent",
        knowledge_base_scope=projection,
    )

    run_goal_progress.assert_awaited_once()
    snapshot_arg = run_goal_progress.await_args.args[0]
    assert snapshot_arg.goal.id == "goal_1"
    assert run_goal_progress.await_args.kwargs == {
        "reason_key": "artifact_action:ctx_action_art_1_sent",
        "allow_waiting_start": True,
        "fallback_knowledge_base_scope": projection,
    }


async def test_artifact_action_resumes_waiting_goal_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    run_goal_progress = AsyncMock()
    monkeypatch.setattr(follow_up.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("waiting")))
    monkeypatch.setattr(follow_up, "run_goal_progress_follow_up", run_goal_progress)

    await follow_up.trigger_goal_progress_after_artifact_action(
        conversation_id="conv_1",
        artifact_action_part_id="ctx_action_art_1_sent",
    )

    run_goal_progress.assert_awaited_once()
    assert run_goal_progress.await_args.kwargs == {
        "reason_key": "artifact_action:ctx_action_art_1_sent",
        "allow_waiting_start": True,
    }


async def test_artifact_action_does_not_wake_waiting_goal_without_artifact_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_goal_progress = AsyncMock()
    monkeypatch.setattr(
        follow_up.GoalService,
        "get_active_goal",
        AsyncMock(return_value=_snapshot("waiting", extra_metadata={})),
    )
    monkeypatch.setattr(follow_up, "run_goal_progress_follow_up", run_goal_progress)

    await follow_up.trigger_goal_progress_after_artifact_action(
        conversation_id="conv_1",
        artifact_action_part_id="ctx_action_art_1_sent",
    )

    run_goal_progress.assert_not_awaited()


async def test_artifact_action_does_not_wake_in_progress_goal_without_artifact_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_goal_progress = AsyncMock()
    monkeypatch.setattr(
        follow_up.GoalService,
        "get_active_goal",
        AsyncMock(return_value=_snapshot("in_progress", extra_metadata={})),
    )
    monkeypatch.setattr(follow_up, "run_goal_progress_follow_up", run_goal_progress)

    await follow_up.trigger_goal_progress_after_artifact_action(
        conversation_id="conv_1",
        artifact_action_part_id="ctx_action_art_1_sent",
    )

    run_goal_progress.assert_not_awaited()


async def test_artifact_action_does_not_wake_terminal_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    run_goal_progress = AsyncMock()
    monkeypatch.setattr(follow_up.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot("completed")))
    monkeypatch.setattr(follow_up, "run_goal_progress_follow_up", run_goal_progress)

    await follow_up.trigger_goal_progress_after_artifact_action(
        conversation_id="conv_1",
        artifact_action_part_id="ctx_action_art_1_sent",
    )

    run_goal_progress.assert_not_awaited()


async def test_artifact_action_goal_progress_queue_uses_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    enqueue_outbox = AsyncMock(return_value="outbox_1")
    monkeypatch.setattr(action_helpers, "enqueue_outbox", enqueue_outbox)
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="xplor", scope_type="account", scope_id="account-a"),)
        )
    )

    await action_helpers.queue_goal_progress_after_artifact_action(
        conversation_id="conv_1",
        user_id="auth0|user_1",
        artifact_action_part_id="ctx_action_art_1_sent",
        knowledge_base_scope=projection,
    )

    enqueue_outbox.assert_awaited_once_with(
        HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
        {
            "conversation_id": "conv_1",
            "user_id": "auth0|user_1",
            "artifact_action_part_id": "ctx_action_art_1_sent",
            "knowledge_base_scope": projection.to_payload(),
        },
    )


async def test_artifact_action_follow_up_queue_uses_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    enqueue_outbox = AsyncMock(return_value="outbox_1")
    monkeypatch.setattr(artifacts, "enqueue_outbox", enqueue_outbox)
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="xplor", scope_type="account", scope_id="account-a"),)
        )
    )
    monkeypatch.setattr(artifacts, "get_knowledge_base_scope", lambda: projection)

    seed_part_id = await artifacts._queue_artifact_action_follow_up(
        conversation_id="conv_1",
        user_id="auth0|user_1",
        artifact_id="art_1",
        artifact_type="draft_email",
        label="Email draft",
        action_name="email_sent",
        event_id="evt_1",
        artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
        summary={"subject": "Hello"},
    )

    assert seed_part_id == "msg_art_art_1_email_sent_evt_1"
    enqueue_outbox.assert_awaited_once_with(
        HANDLER_ARTIFACT_ACTION_FOLLOW_UP,
        {
            "conversation_id": "conv_1",
            "user_id": "auth0|user_1",
            "artifact_id": "art_1",
            "artifact_type": "draft_email",
            "label": "Email draft",
            "action_name": "email_sent",
            "event_id": "evt_1",
            "artifact_action_part_id": "ctx_action_art_1_email_sent_evt_1",
            "summary": {"subject": "Hello"},
            "seed_part_id": "msg_art_art_1_email_sent_evt_1",
            "knowledge_base_scope": projection.to_payload(),
        },
    )
