from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from framework.agents.message_seq import SEQ_KEY
from framework.database._sqlstate import PG_UNIQUE_VIOLATION
from framework.services.agent_follow_up_service import trigger_agent_follow_up
from framework.services.conversation_service import is_duplicate_conversation_part_error

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


class _FakeAgent:
    def __init__(self) -> None:
        self.run_calls: list[dict] = []

    async def run(self, **kwargs):  # type: ignore[override]
        self.run_calls.append(kwargs)
        if False:
            yield None


class _FakePgIntegrityOrig(Exception):
    def __init__(self, *, constraint_name: str) -> None:
        super().__init__("duplicate key")
        self.pgcode = PG_UNIQUE_VIOLATION
        self.constraint_name = constraint_name


def _duplicate_part_error(part_id: str, *, constraint_name: str = "conversation_parts_pkey") -> IntegrityError:
    return IntegrityError(
        statement="INSERT INTO conversation_parts ...",
        params={"part_id": part_id},
        orig=_FakePgIntegrityOrig(constraint_name=constraint_name),
    )


def test_duplicate_conversation_part_classifier_only_absorbs_primary_key_conflicts():
    pkey_error = _duplicate_part_error("msg_seed", constraint_name="conversation_parts_pkey")
    seq_error = _duplicate_part_error("msg_seed", constraint_name="idx_cp_conversation_seq")

    assert is_duplicate_conversation_part_error(pkey_error) is True
    assert is_duplicate_conversation_part_error(seq_error) is False


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_persists_hidden_seed_and_runs_agent():
    fake_agent = _FakeAgent()

    with (
        patch(
            "framework.services.agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(return_value=SimpleNamespace(agent_id="agent_123")),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[{"role": "assistant", "content": "Pick one.", SEQ_KEY: 7}]),
        ) as history_mock,
        patch(
            "framework.services.agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed")),
        ) as add_user_mock,
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ) as factory_mock,
        patch(
            "framework.services.agent_follow_up_service.get_tenant_context",
            return_value=("tenant-a", "auth0|user_123"),
        ),
        patch(
            "framework.services.agent_follow_up_service.prime_tenant_artifact_types_best_effort",
            new=AsyncMock(),
        ) as prime_artifact_types_mock,
        patch("framework.services.agent_follow_up_service.build_call_id", return_value="followup_call"),
    ):
        result = await trigger_agent_follow_up(
            conversation_id="conv_123",
            prompt="User picked Plan A",
            seed_part_id="msg_seed",
            trigger_type="artifact_action_follow_up",
            trigger_display="Choice Card: choice selected",
            call_id_prefix="artifact_followup",
            extra_metadata={"artifact_id": "art_123"},
        )

    assert result.seed_part_id == "msg_seed"
    assert result.skipped is False
    history_mock.assert_awaited_once_with("conv_123", parent_call_id=None)
    factory_mock.assert_awaited_once_with("agent_123")
    prime_artifact_types_mock.assert_awaited_once_with("tenant-a")

    add_kwargs = add_user_mock.await_args.kwargs
    assert add_kwargs["conversation_id"] == "conv_123"
    assert add_kwargs["content"] == "User picked Plan A"
    assert add_kwargs["seq"] == 10
    assert add_kwargs["part_id"] == "msg_seed"
    assert add_kwargs["extra_metadata"] == {
        "ui_hidden": True,
        "trigger_type": "artifact_action_follow_up",
        "trigger_display": "Choice Card: choice selected",
        "artifact_id": "art_123",
    }

    assert len(fake_agent.run_calls) == 1
    run_kwargs = fake_agent.run_calls[0]
    assert run_kwargs["input"] == "User picked Plan A"
    assert run_kwargs["call_id"] == "followup_call"
    assert run_kwargs["conversation_id"] == "conv_123"
    assert run_kwargs["message_id"] == "msg_seed"
    assert run_kwargs["initial_seq"] == 11
    assert run_kwargs["conversation_history"] == [{"role": "assistant", "content": "Pick one.", SEQ_KEY: 7}]
    assert "conversation_history_seq_map" not in run_kwargs
    assert run_kwargs["history_preloaded"] is True


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_marks_empty_history_as_preloaded():
    fake_agent = _FakeAgent()

    with (
        patch(
            "framework.services.agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(return_value=SimpleNamespace(agent_id="agent_123")),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "framework.services.agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed")),
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
    ):
        result = await trigger_agent_follow_up(
            conversation_id="conv_123",
            prompt="User picked Plan A",
            seed_part_id="msg_seed",
            trigger_type="artifact_action_follow_up",
            trigger_display="Choice Card: choice selected",
            call_id_prefix="artifact_followup",
        )

    assert result.skipped is False
    assert len(fake_agent.run_calls) == 1
    run_kwargs = fake_agent.run_calls[0]
    assert run_kwargs["conversation_history"] == []
    assert "conversation_history_seq_map" not in run_kwargs
    assert run_kwargs["history_preloaded"] is True


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_skips_duplicate_seed_by_default():
    fake_agent = _FakeAgent()

    with (
        patch(
            "framework.services.agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(return_value=SimpleNamespace(agent_id="agent_123")),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[{"role": "user", "content": "Background job finished", SEQ_KEY: 7}]),
        ),
        patch(
            "framework.services.agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(side_effect=_duplicate_part_error("msg_seed")),
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ) as factory_mock,
    ):
        result = await trigger_agent_follow_up(
            conversation_id="conv_123",
            prompt="User picked Plan A",
            seed_part_id="msg_seed",
            trigger_type="artifact_action_follow_up",
            trigger_display="Choice Card: choice selected",
            call_id_prefix="artifact_followup",
        )

    assert result.skipped is True
    factory_mock.assert_not_awaited()
    assert fake_agent.run_calls == []


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_can_continue_after_duplicate_seed():
    fake_agent = _FakeAgent()

    with (
        patch(
            "framework.services.agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(return_value=SimpleNamespace(agent_id="agent_123")),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(
                return_value=[
                    {
                        "role": "user",
                        "content": "<system_context>now</system_context>\n\nBackground job finished",
                        SEQ_KEY: 7,
                    }
                ]
            ),
        ),
        patch(
            "framework.services.agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(side_effect=_duplicate_part_error("msg_seed")),
        ),
        patch(
            "framework.services.agent_follow_up_service.ConversationService.get_conversation_parts",
            new=AsyncMock(return_value=[SimpleNamespace(id="msg_seed", seq=7)]),
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
    ):
        result = await trigger_agent_follow_up(
            conversation_id="conv_123",
            prompt="Background job finished",
            seed_part_id="msg_seed",
            trigger_type="background_followup",
            trigger_display="Background task completed",
            call_id_prefix="agent_bg_followup",
            run_on_duplicate_seed=True,
            run_kwargs={"selected_tools": []},
        )

    assert result.skipped is False
    assert len(fake_agent.run_calls) == 1
    assert fake_agent.run_calls[0]["initial_seq"] == 11
    assert fake_agent.run_calls[0]["conversation_history"] == []
    assert "conversation_history_seq_map" not in fake_agent.run_calls[0]
    assert fake_agent.run_calls[0]["history_preloaded"] is True
    assert fake_agent.run_calls[0]["selected_tools"] == []
