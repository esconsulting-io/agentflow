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
    GOAL_MODE_PROMPT_BLOCK_NAME,
)
from framework.prompts.runtime_blocks import (
    extract_persisted_runtime_user_context_blocks,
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


async def test_active_goal_turn_adds_no_state_block_and_reads_no_goal_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Goal mode contributes nothing to the request-scoped runtime blocks.

    Durable goal state reaches the model as persisted ``<goal_transition>``
    events, so a goal turn renders no live goal state at all: it reconciles the
    events and attaches the static guidance. When no re-anchor is due, the
    reconcile is a plain state check with no re-anchor argument.
    """
    request_context = RuntimeContext(
        memory_enabled=True, runtime_prompt_blocks={"page": "<page_context>Account</page_context>"}
    )
    snapshot = _snapshot()
    get_active_goal = AsyncMock(return_value=snapshot)
    list_continuations = AsyncMock(return_value=[_continuation()])
    get_marker = AsyncMock(return_value=_marker())
    count_messages = AsyncMock(return_value=4)
    mark_reminder = AsyncMock(return_value=False)
    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", get_active_goal)
    reconcile = AsyncMock()
    monkeypatch.setattr(prep_mod.GoalService, "list_continuations", list_continuations)
    monkeypatch.setattr(prep_mod.GoalService, "try_mark_goal_reminder_injected", mark_reminder)
    monkeypatch.setattr(prep_mod.GoalService, "reconcile_goal_state_event", reconcile)
    monkeypatch.setattr(prep_mod.ConversationService, "get_marker", get_marker)
    monkeypatch.setattr(prep_mod.ConversationService, "count_visible_root_message_parts", count_messages)

    added = await prep_mod._enter_goal_mode_for_turn(
        request_context,
        conversation_id="conv_1",
    )

    assert added is snapshot
    get_active_goal.assert_awaited_once_with("conv_1")
    count_messages.assert_awaited_once_with("conv_1")
    mark_reminder.assert_awaited_once_with("goal_1", message_count=5, interval=10)
    reconcile.assert_awaited_once_with(snapshot, reanchor_at_message_count=None)
    list_continuations.assert_not_awaited()
    get_marker.assert_not_awaited()
    assert request_context.goal_mode_active is True
    assert "active_goal" not in request_context.runtime_prompt_blocks
    assert extract_persisted_runtime_user_context_blocks(request_context) == ["<page_context>Account</page_context>"]
    # The static guidance is a session-region system block, not a user-turn
    # reminder: a reminder is dropped by the next rebuild of the same turn.
    assert request_context.runtime_prompt_blocks[GOAL_MODE_PROMPT_BLOCK_NAME].startswith(
        f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>"
    )
    assert request_context.user_prompt_reminder_blocks == []


async def test_due_reanchor_is_persisted_as_a_goal_transition_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """The periodic re-anchor is a persisted event, not a live-turn reminder.

    It used to be an ``<active_goal_reminder>`` block appended to the user turn
    inside ``<system_reminders>``. Reminders are not written into the turn's
    replay input, so the next rebuild of that same turn dropped it: the live
    request and its own replay rendered different bytes and the prompt-cache
    prefix broke on the very next request -- the exact defeater the goal
    redesign removed everywhere else.
    """
    request_context = RuntimeContext(memory_enabled=True)
    snapshot = _snapshot()
    list_continuations = AsyncMock(return_value=[_continuation()])
    get_marker = AsyncMock(return_value=_marker())
    reconcile = AsyncMock()
    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(prep_mod.GoalService, "list_continuations", list_continuations)
    monkeypatch.setattr(prep_mod.GoalService, "try_mark_goal_reminder_injected", AsyncMock(return_value=True))
    monkeypatch.setattr(prep_mod.GoalService, "reconcile_goal_state_event", reconcile)
    monkeypatch.setattr(prep_mod.ConversationService, "get_marker", get_marker)
    monkeypatch.setattr(prep_mod.ConversationService, "count_visible_root_message_parts", AsyncMock(return_value=9))

    added = await prep_mod._enter_goal_mode_for_turn(
        request_context,
        conversation_id="conv_1",
    )

    assert added is not None
    reconcile.assert_awaited_once_with(snapshot, reanchor_at_message_count=10)
    # Nothing goal-shaped rides the user turn, and no live continuation or
    # marker read is left in the request path at all.
    assert request_context.user_prompt_reminder_blocks == []
    assert request_context.user_prompt_prefix_blocks == []
    list_continuations.assert_not_awaited()
    get_marker.assert_not_awaited()
    assert GOAL_MODE_PROMPT_BLOCK_NAME in request_context.runtime_prompt_blocks


async def test_active_goal_runtime_context_skips_without_active_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_context = RuntimeContext(memory_enabled=True)
    get_active_goal = AsyncMock(return_value=None)
    list_continuations = AsyncMock()
    get_marker = AsyncMock()
    count_messages = AsyncMock()
    mark_reminder = AsyncMock()
    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", get_active_goal)
    monkeypatch.setattr(prep_mod.GoalService, "list_continuations", list_continuations)
    monkeypatch.setattr(prep_mod.GoalService, "try_mark_goal_reminder_injected", mark_reminder)
    monkeypatch.setattr(prep_mod.GoalService, "reconcile_goal_state_event", AsyncMock())
    monkeypatch.setattr(prep_mod.ConversationService, "get_marker", get_marker)
    monkeypatch.setattr(prep_mod.ConversationService, "count_visible_root_message_parts", count_messages)

    added = await prep_mod._enter_goal_mode_for_turn(
        request_context,
        conversation_id="conv_1",
    )

    assert added is None
    get_active_goal.assert_awaited_once_with("conv_1")
    list_continuations.assert_not_awaited()
    get_marker.assert_not_awaited()
    count_messages.assert_awaited_once_with("conv_1")
    mark_reminder.assert_not_awaited()
    assert "active_goal" not in request_context.runtime_prompt_blocks
    assert GOAL_MODE_PROMPT_BLOCK_NAME not in request_context.runtime_prompt_blocks
    assert request_context.user_prompt_reminder_blocks == []
    assert request_context.goal_mode_active is False


async def test_refreshing_after_the_goal_ends_removes_the_guidance_from_the_system_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Goal end is an edge: the session region drops the guidance exactly once."""
    request_context = RuntimeContext(memory_enabled=True)
    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(prep_mod.GoalService, "try_mark_goal_reminder_injected", AsyncMock(return_value=False))
    monkeypatch.setattr(prep_mod.GoalService, "reconcile_goal_state_event", AsyncMock())
    monkeypatch.setattr(prep_mod.ConversationService, "count_visible_root_message_parts", AsyncMock(return_value=4))

    await prep_mod.refresh_goal_mode_for_turn(request_context, conversation_id="conv_1")
    assert GOAL_MODE_PROMPT_BLOCK_NAME in request_context.runtime_prompt_blocks

    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", AsyncMock(return_value=None))
    await prep_mod.refresh_goal_mode_for_turn(request_context, conversation_id="conv_1")

    assert GOAL_MODE_PROMPT_BLOCK_NAME not in request_context.runtime_prompt_blocks
    assert request_context.goal_mode_active is False
