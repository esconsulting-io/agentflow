from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import chat_preparation as prep_mod
from framework.database.base import ConversationMarkerData
from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GoalContinuationData, GoalCriterionData, GoalRunData, GoalSnapshot
from framework.prompts.runtime_block_names import (
    ACTIVE_GOAL_REMINDER_BLOCK_NAME,
    ACTIVE_GOAL_RUNTIME_BLOCK_NAME,
    GOAL_MODE_PROMPT_BLOCK_NAME,
)
from framework.prompts.runtime_blocks import (
    extract_persisted_runtime_user_context_blocks,
    extract_runtime_user_context_blocks,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 18, 12, 0, 0)


def _snapshot() -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book a meeting with Contact A at Account 1",
            status="in_progress",
            version=2,
            created_at=_now(),
            updated_at=_now(),
        ),
        criteria=[
            GoalCriterionData(
                id="gcrit_1",
                goal_id="goal_1",
                title="Send the scheduling email",
                status="pending",
                ordinal=0,
                created_at=_now(),
                updated_at=_now(),
            )
        ],
    )


def _marker() -> ConversationMarkerData:
    return ConversationMarkerData(
        id="cm_goal_1",
        conversation_id="conv_1",
        kind="needs_reply",
        source_type="goal",
        source_id="goal_1",
        created_at=_now(),
        updated_at=_now(),
    )


def _continuation() -> GoalContinuationData:
    return GoalContinuationData(
        id="gcont_1",
        goal_id="goal_1",
        conversation_id="conv_1",
        goal_version=2,
        status="active",
        summary="Waiting for Contact A to reply",
        workflow_id="workflow_1",
        workflow_run_id="run_1",
        created_at=_now(),
        updated_at=_now(),
    )


async def test_paused_goal_summary_does_not_prepare_agent_active_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_active_goal = AsyncMock()
    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", get_active_goal)

    prepared = await prep_mod._prepare_active_goal_review_target(
        SimpleNamespace(
            metadata={
                "active_goal_id": "goal_1",
                "active_goal_status": "paused",
            }
        ),
        conversation_id="conv_1",
        surface="chat",
    )

    assert prepared.snapshot is None
    assert prepared.duration_ms is None
    get_active_goal.assert_not_awaited()


async def test_active_goal_runtime_context_loads_from_goal_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    request_context = RuntimeContext(runtime_prompt_blocks={"page": "<page_context>Account</page_context>"})
    snapshot = _snapshot()
    get_active_goal = AsyncMock(return_value=snapshot)
    list_continuations = AsyncMock(return_value=[_continuation()])
    get_marker = AsyncMock(return_value=_marker())
    list_drift_flags = AsyncMock(return_value=[])
    count_messages = AsyncMock(return_value=4)
    mark_reminder = AsyncMock(return_value=False)
    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", get_active_goal)
    monkeypatch.setattr(prep_mod.GoalService, "list_continuations", list_continuations)
    monkeypatch.setattr(prep_mod.GoalService, "list_unresolved_drift_flags", list_drift_flags)
    monkeypatch.setattr(prep_mod.GoalService, "try_mark_goal_reminder_injected", mark_reminder)
    monkeypatch.setattr(prep_mod.ConversationService, "get_marker", get_marker)
    monkeypatch.setattr(prep_mod.ConversationService, "count_visible_root_message_parts", count_messages)

    added = await prep_mod._add_active_goal_runtime_prompt_block(
        request_context,
        conversation_id="conv_1",
    )

    assert added is snapshot
    get_active_goal.assert_awaited_once_with("conv_1")
    list_continuations.assert_awaited_once_with("goal_1", limit=20)
    list_drift_flags.assert_awaited_once_with("goal_1")
    get_marker.assert_awaited_once()
    count_messages.assert_awaited_once_with("conv_1")
    mark_reminder.assert_awaited_once_with("goal_1", message_count=5, interval=10)
    assert request_context.goal_mode_active is True
    goal_block = request_context.runtime_prompt_blocks[ACTIVE_GOAL_RUNTIME_BLOCK_NAME]
    assert "checkpoint_goal" not in goal_block
    assert "Book a meeting with Contact A at Account 1" in goal_block
    assert "needs_reply" in goal_block
    assert "Waiting for Contact A to reply" in goal_block
    assert "workflow_1" not in goal_block
    assert extract_runtime_user_context_blocks(request_context) == [
        "<page_context>Account</page_context>",
        goal_block,
    ]
    assert extract_persisted_runtime_user_context_blocks(request_context) == ["<page_context>Account</page_context>"]
    assert any(
        block.startswith(f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>") for block in request_context.user_prompt_reminder_blocks
    )
    assert not any(
        block.startswith(f"<{ACTIVE_GOAL_REMINDER_BLOCK_NAME}>")
        for block in request_context.user_prompt_reminder_blocks
    )


async def test_active_goal_runtime_context_adds_due_progress_reminder(monkeypatch: pytest.MonkeyPatch) -> None:
    request_context = RuntimeContext()
    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(prep_mod.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(prep_mod.GoalService, "list_unresolved_drift_flags", AsyncMock(return_value=[]))
    monkeypatch.setattr(prep_mod.GoalService, "try_mark_goal_reminder_injected", AsyncMock(return_value=True))
    monkeypatch.setattr(prep_mod.ConversationService, "get_marker", AsyncMock(return_value=None))
    monkeypatch.setattr(prep_mod.ConversationService, "count_visible_root_message_parts", AsyncMock(return_value=9))

    added = await prep_mod._add_active_goal_runtime_prompt_block(
        request_context,
        conversation_id="conv_1",
    )

    assert added is not None
    assert any(
        block.startswith(f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>") for block in request_context.user_prompt_reminder_blocks
    )
    assert any(
        block.startswith(f"<{ACTIVE_GOAL_REMINDER_BLOCK_NAME}>")
        for block in request_context.user_prompt_reminder_blocks
    )


async def test_active_goal_runtime_context_skips_without_active_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_context = RuntimeContext()
    get_active_goal = AsyncMock(return_value=None)
    list_continuations = AsyncMock()
    list_drift_flags = AsyncMock()
    get_marker = AsyncMock()
    count_messages = AsyncMock()
    mark_reminder = AsyncMock()
    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", get_active_goal)
    monkeypatch.setattr(prep_mod.GoalService, "list_continuations", list_continuations)
    monkeypatch.setattr(prep_mod.GoalService, "list_unresolved_drift_flags", list_drift_flags)
    monkeypatch.setattr(prep_mod.GoalService, "try_mark_goal_reminder_injected", mark_reminder)
    monkeypatch.setattr(prep_mod.ConversationService, "get_marker", get_marker)
    monkeypatch.setattr(prep_mod.ConversationService, "count_visible_root_message_parts", count_messages)

    added = await prep_mod._add_active_goal_runtime_prompt_block(
        request_context,
        conversation_id="conv_1",
    )

    assert added is None
    get_active_goal.assert_awaited_once_with("conv_1")
    list_continuations.assert_not_awaited()
    list_drift_flags.assert_not_awaited()
    get_marker.assert_not_awaited()
    count_messages.assert_awaited_once_with("conv_1")
    mark_reminder.assert_not_awaited()
    assert ACTIVE_GOAL_RUNTIME_BLOCK_NAME not in request_context.runtime_prompt_blocks
    assert request_context.user_prompt_reminder_blocks == []
    assert request_context.goal_mode_active is False
