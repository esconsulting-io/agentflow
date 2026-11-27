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

    prepared = await prep_mod._prepare_active_goal(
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
    events and attaches the static guidance.
    """
    request_context = RuntimeContext(
        memory_enabled=True, runtime_prompt_blocks={"page": "<page_context>Account</page_context>"}
    )
    snapshot = _snapshot()
    get_active_goal = AsyncMock(return_value=snapshot)
    list_continuations = AsyncMock(return_value=[_continuation()])
    get_marker = AsyncMock(return_value=_marker())
    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", get_active_goal)
    reconcile = AsyncMock()
    monkeypatch.setattr(prep_mod.GoalService, "list_continuations", list_continuations)
    monkeypatch.setattr(prep_mod.GoalService, "reconcile_goal_state_event", reconcile)
    monkeypatch.setattr(prep_mod.ConversationService, "get_marker", get_marker)

    added = await prep_mod._enter_goal_mode_for_turn(
        request_context,
        conversation_id="conv_1",
    )

    assert added is snapshot
    get_active_goal.assert_awaited_once_with("conv_1")
    reconcile.assert_awaited_once_with(snapshot)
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


async def test_active_goal_runtime_context_skips_without_active_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_context = RuntimeContext(memory_enabled=True)
    get_active_goal = AsyncMock(return_value=None)
    list_continuations = AsyncMock()
    get_marker = AsyncMock()
    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", get_active_goal)
    monkeypatch.setattr(prep_mod.GoalService, "list_continuations", list_continuations)
    monkeypatch.setattr(prep_mod.GoalService, "reconcile_goal_state_event", AsyncMock())
    monkeypatch.setattr(prep_mod.ConversationService, "get_marker", get_marker)

    added = await prep_mod._enter_goal_mode_for_turn(
        request_context,
        conversation_id="conv_1",
    )

    assert added is None
    get_active_goal.assert_awaited_once_with("conv_1")
    list_continuations.assert_not_awaited()
    get_marker.assert_not_awaited()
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
    monkeypatch.setattr(prep_mod.GoalService, "reconcile_goal_state_event", AsyncMock())

    await prep_mod.refresh_goal_mode_for_turn(request_context, conversation_id="conv_1")
    assert GOAL_MODE_PROMPT_BLOCK_NAME in request_context.runtime_prompt_blocks

    monkeypatch.setattr(prep_mod.GoalService, "get_active_goal", AsyncMock(return_value=None))
    await prep_mod.refresh_goal_mode_for_turn(request_context, conversation_id="conv_1")

    assert GOAL_MODE_PROMPT_BLOCK_NAME not in request_context.runtime_prompt_blocks
    assert request_context.goal_mode_active is False
