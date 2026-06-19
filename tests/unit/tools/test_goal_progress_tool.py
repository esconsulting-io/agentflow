from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from tools.internal import goal_progress as goal_progress_tool

pytestmark = [pytest.mark.unit, pytest.mark.fast]


async def _collect_async(async_iterable):
    return [item async for item in async_iterable]


@pytest.mark.asyncio
async def test_update_goal_progress_persists_sanitized_criterion_statuses(monkeypatch):
    conversation = SimpleNamespace(
        id="conv-goal",
        metadata={
            "active_goal": {
                "version": 1,
                "status": "active",
                "source": "slash_command",
                "objective": "Ship customer export",
                "acceptance_criteria": ["Export customer Alice", "Local smoke passes"],
            }
        },
    )
    update_conversation = AsyncMock(return_value=None)
    monkeypatch.setattr(
        goal_progress_tool.ConversationService,
        "get_conversation",
        AsyncMock(return_value=conversation),
    )
    monkeypatch.setattr(goal_progress_tool.ConversationService, "update_conversation", update_conversation)

    results = await _collect_async(
        goal_progress_tool.update_goal_progress(
            criteria_updates=[
                {"criterion_index": 1, "status": "completed"},
                {"criterion_index": 2, "status": "in_progress"},
            ],
            conversation_id="conv-goal",
            message_id="msg-goal",
        )
    )

    assert results == [
        {
            "version": 1,
            "status": "in_progress",
            "completed_count": 1,
            "total_count": 2,
            "updated_at": results[0]["updated_at"],
            "criteria": [
                {"criterion_index": 1, "status": "completed"},
                {"criterion_index": 2, "status": "in_progress"},
            ],
        }
    ]
    assert results[0]["updated_at"].endswith("Z")
    serialized_result = str(results[0])
    assert "Ship customer export" not in serialized_result
    assert "Alice" not in serialized_result
    assert "Local smoke passes" not in serialized_result

    update_conversation.assert_awaited_once()
    metadata = update_conversation.await_args.kwargs["metadata"]
    progress = metadata["active_goal"]["progress"]
    assert progress["status"] == "in_progress"
    assert progress["completed_count"] == 1
    assert progress["total_count"] == 2
    assert progress["criteria"] == [
        {"criterion_index": 1, "status": "completed"},
        {"criterion_index": 2, "status": "in_progress"},
    ]


@pytest.mark.asyncio
async def test_update_goal_progress_rejects_missing_active_goal(monkeypatch):
    monkeypatch.setattr(
        goal_progress_tool.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(id="conv-goal", metadata={})),
    )

    with pytest.raises(ToolError, match="No active goal"):
        await _collect_async(
            goal_progress_tool.update_goal_progress(
                criteria_updates=[{"criterion_index": 1, "status": "completed"}],
                conversation_id="conv-goal",
            )
        )


@pytest.mark.asyncio
async def test_update_goal_progress_rejects_out_of_range_criterion(monkeypatch):
    conversation = SimpleNamespace(
        id="conv-goal",
        metadata={
            "active_goal": {
                "version": 1,
                "status": "active",
                "source": "slash_command",
                "objective": "Ship",
                "acceptance_criteria": ["Tests pass"],
            }
        },
    )
    update_conversation = AsyncMock(return_value=None)
    monkeypatch.setattr(
        goal_progress_tool.ConversationService,
        "get_conversation",
        AsyncMock(return_value=conversation),
    )
    monkeypatch.setattr(goal_progress_tool.ConversationService, "update_conversation", update_conversation)

    with pytest.raises(ToolError, match="exceeds the 1 acceptance criteria"):
        await _collect_async(
            goal_progress_tool.update_goal_progress(
                criteria_updates=[{"criterion_index": 2, "status": "completed"}],
                conversation_id="conv-goal",
            )
        )

    update_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_goal_progress_rejects_coerced_criterion_index(monkeypatch):
    get_conversation = AsyncMock()
    monkeypatch.setattr(goal_progress_tool.ConversationService, "get_conversation", get_conversation)

    with pytest.raises(ToolError, match="criteria_updates payload is invalid"):
        await _collect_async(
            goal_progress_tool.update_goal_progress(
                criteria_updates=[{"criterion_index": "1", "status": "completed"}],
                conversation_id="conv-goal",
            )
        )

    get_conversation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [1, ["completed"], {"value": "completed"}])
async def test_update_goal_progress_rejects_non_string_status(monkeypatch, status):
    get_conversation = AsyncMock()
    monkeypatch.setattr(goal_progress_tool.ConversationService, "get_conversation", get_conversation)

    with pytest.raises(ToolError, match="status must be one of"):
        await _collect_async(
            goal_progress_tool.update_goal_progress(
                status=status,
                conversation_id="conv-goal",
            )
        )

    get_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_goal_progress_requires_all_criteria_before_completed_status(monkeypatch):
    conversation = SimpleNamespace(
        id="conv-goal",
        metadata={
            "active_goal": {
                "version": 1,
                "status": "active",
                "source": "slash_command",
                "objective": "Ship",
                "acceptance_criteria": ["Tests pass", "Smoke passes"],
            }
        },
    )
    monkeypatch.setattr(
        goal_progress_tool.ConversationService,
        "get_conversation",
        AsyncMock(return_value=conversation),
    )
    monkeypatch.setattr(goal_progress_tool.ConversationService, "update_conversation", AsyncMock(return_value=None))

    with pytest.raises(ToolError, match="cannot be completed"):
        await _collect_async(
            goal_progress_tool.update_goal_progress(
                criteria_updates=[{"criterion_index": 1, "status": "completed"}],
                status="completed",
                conversation_id="conv-goal",
            )
        )


@pytest.mark.asyncio
async def test_update_goal_progress_accepts_status_only_with_empty_update_list(monkeypatch):
    conversation = SimpleNamespace(
        id="conv-goal",
        metadata={
            "active_goal": {
                "version": 1,
                "status": "active",
                "source": "slash_command",
                "objective": "Ship",
                "acceptance_criteria": ["Tests pass", "Smoke passes"],
            }
        },
    )
    update_conversation = AsyncMock(return_value=None)
    monkeypatch.setattr(
        goal_progress_tool.ConversationService,
        "get_conversation",
        AsyncMock(return_value=conversation),
    )
    monkeypatch.setattr(goal_progress_tool.ConversationService, "update_conversation", update_conversation)

    results = await _collect_async(
        goal_progress_tool.update_goal_progress(
            criteria_updates=[],
            status="blocked",
            conversation_id="conv-goal",
        )
    )

    assert results[0]["status"] == "blocked"
    assert results[0]["completed_count"] == 0
    assert results[0]["criteria"] == [
        {"criterion_index": 1, "status": "pending"},
        {"criterion_index": 2, "status": "pending"},
    ]
    update_conversation.assert_awaited_once()
