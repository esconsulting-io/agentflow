from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from framework.batch.processor import _trigger_agent_background_followup


class _FakeAgent:
    def __init__(self) -> None:
        self.run_calls: list[dict] = []

    async def run(self, **kwargs):  # type: ignore[override]
        self.run_calls.append(kwargs)
        if False:
            yield None


@pytest.mark.asyncio
async def test_background_followup_continues_when_seed_part_already_exists():
    fake_agent = _FakeAgent()
    duplicate_error = IntegrityError(
        statement="INSERT INTO conversation_parts ...",
        params={"part_id": "msg_bg_job_123"},
        orig=Exception('duplicate key value violates unique constraint "conversation_parts_pkey"'),
    )

    with (
        patch(
            "framework.batch.processor.ConversationService.get_conversation",
            new=AsyncMock(return_value=SimpleNamespace(agent_id="agent_123")),
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "framework.batch.processor.ConversationService.reserve_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.batch.processor.ConversationService.add_user_message_part",
            new=AsyncMock(side_effect=duplicate_error),
        ),
    ):
        await _trigger_agent_background_followup(
            job_id="job_123",
            conversation_id="conv_123",
            role="tool",
            tool_name="tool_x",
            tool_call_id="call_123",
            success=True,
            result={"ok": True},
            trigger_type="background_tool",
            trigger_display="Background tool completed",
        )

    assert len(fake_agent.run_calls) == 1
    assert fake_agent.run_calls[0]["message_id"] == "msg_bg_job_123"
    assert fake_agent.run_calls[0]["initial_seq"] == 11


@pytest.mark.asyncio
async def test_background_followup_re_raises_non_duplicate_insert_errors():
    fake_agent = _FakeAgent()

    with (
        patch(
            "framework.batch.processor.ConversationService.get_conversation",
            new=AsyncMock(return_value=SimpleNamespace(agent_id="agent_123")),
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "framework.batch.processor.ConversationService.reserve_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.batch.processor.ConversationService.add_user_message_part",
            new=AsyncMock(side_effect=RuntimeError("database unavailable")),
        ),
    ):
        with pytest.raises(RuntimeError, match="database unavailable"):
            await _trigger_agent_background_followup(
                job_id="job_123",
                conversation_id="conv_123",
                role="tool",
                tool_name="tool_x",
                tool_call_id="call_123",
                success=True,
                result={"ok": True},
                trigger_type="background_tool",
                trigger_display="Background tool completed",
            )
