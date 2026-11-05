from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from framework.agents.message_seq import SEQ_KEY
from framework.database._sqlstate import PG_UNIQUE_VIOLATION
from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.models.executable import Event, EventType
from framework.services import root_agent_follow_up_service
from framework.services.conversation_service import is_duplicate_conversation_part_error
from framework.services.root_agent_follow_up_service import trigger_agent_follow_up

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]

# The hidden seed row's immutable timestamp. The follow-up run stamps its live
# ``<sent_at/>`` anchor from this exact value so the anchor a later rebuild
# renders from the same row is byte-identical.
_SEED_STARTED_AT = datetime(2026, 4, 20, 9, 0, 0)


@pytest.fixture(autouse=True)
def _default_no_existing_follow_up_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=None),
    )


class _FakeAgent:
    def __init__(self, events: list[Event] | None = None) -> None:
        self.run_calls: list[dict] = []
        self._events = events or []

    async def run(self, **kwargs):  # type: ignore[override]
        self.run_calls.append(kwargs)
        for event in self._events:
            yield event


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
            "framework.services.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=None, creation_scope=None)
            ),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[{"role": "assistant", "content": "Pick one.", SEQ_KEY: 7}]),
        ) as history_mock,
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ) as add_user_mock,
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ) as factory_mock,
        patch(
            "framework.services.root_agent_follow_up_service.get_tenant_context",
            return_value=("tenant-a", "auth0|user_123"),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.prime_tenant_artifact_types_best_effort",
            new=AsyncMock(),
        ) as prime_artifact_types_mock,
        patch("framework.services.root_agent_follow_up_service.build_call_id", return_value="follow_up_call"),
    ):
        result = await trigger_agent_follow_up(
            conversation_id="conv_123",
            prompt="User picked Plan A",
            seed_part_id="msg_seed",
            trigger_type="artifact_action_follow_up",
            trigger_display="Choice Card: choice selected",
            call_id_prefix="artifact_follow_up",
            extra_metadata={"artifact_id": "art_123"},
        )

    assert result.seed_part_id == "msg_seed"
    assert result.skipped is False
    assert result.root_call_id == "follow_up_call"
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
    assert run_kwargs["call_id"] == "follow_up_call"
    assert run_kwargs["conversation_id"] == "conv_123"
    assert run_kwargs["message_id"] == "msg_seed"
    assert run_kwargs["initial_seq"] == 11
    assert run_kwargs["conversation_history"] == [{"role": "assistant", "content": "Pick one.", SEQ_KEY: 7}]
    assert "conversation_history_seq_map" not in run_kwargs
    assert run_kwargs["history_preloaded"] is True
    assert run_kwargs["user_id"] == "auth0|user_123"


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_uses_explicit_user_id_for_worker_runs():
    question_event = Event(
        type=EventType.QUESTION_REQUIRED,
        call_id="ask_question_call",
        root_call_id="followup_call",
        content={"id": "question_1", "tool_name": "ask_question"},
    )
    fake_agent = _FakeAgent(events=[question_event])

    with (
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=None, creation_scope=None)
            ),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.get_tenant_context",
            return_value=("tenant-a", None),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.record_conversation_run_event_markers",
            new=AsyncMock(),
        ) as record_markers,
        patch("framework.services.root_agent_follow_up_service.build_call_id", return_value="followup_call"),
    ):
        await trigger_agent_follow_up(
            conversation_id="conv_123",
            prompt="Continue the goal",
            seed_part_id="msg_seed",
            trigger_type="goal_progress",
            trigger_display="Continuing goal",
            call_id_prefix="goal_progress",
            conversation_run_id="run_123",
            run_user_id="auth0|goal_owner",
        )

    assert fake_agent.run_calls[0]["user_id"] == "auth0|goal_owner"
    record_markers.assert_awaited_once_with(
        event=question_event,
        conversation_id="conv_123",
        user_id="auth0|goal_owner",
        run_id="run_123",
    )


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_marks_empty_history_as_preloaded():
    fake_agent = _FakeAgent()

    with (
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=None, creation_scope=None)
            ),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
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
            call_id_prefix="artifact_follow_up",
        )

    assert result.skipped is False
    assert len(fake_agent.run_calls) == 1
    run_kwargs = fake_agent.run_calls[0]
    assert run_kwargs["conversation_history"] == []
    assert "conversation_history_seq_map" not in run_kwargs
    assert run_kwargs["history_preloaded"] is True


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_surfaces_root_error_event_as_failure():
    """A root ERROR event in the drained stream must yield a failed result, not a
    silent ``skipped=False`` success. ``agent.run`` reports failures as in-stream
    ``Event.error`` rather than raising."""
    error_event = Event.error(
        call_id="follow_up_call",
        error_message="boom in follow-up turn",
        error_type="ChatError",
    )
    fake_agent = _FakeAgent(events=[error_event])

    with (
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=None, creation_scope=None)
            ),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
        patch("framework.services.root_agent_follow_up_service.build_call_id", return_value="follow_up_call"),
    ):
        result = await trigger_agent_follow_up(
            conversation_id="conv_123",
            prompt="Background job finished",
            seed_part_id="msg_seed",
            trigger_type="background_follow_up",
            trigger_display="Background task completed",
            call_id_prefix="agent_bg_follow_up",
        )

    assert result.skipped is False
    assert result.failed is True
    assert result.error is not None
    assert result.error["error_type"] == "ChatError"
    assert result.error["error_message"] == "boom in follow-up turn"


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_projects_interaction_markers_for_hidden_runs():
    question_event = Event(
        type=EventType.QUESTION_REQUIRED,
        call_id="ask_question_call",
        root_call_id="follow_up_call",
        content={"id": "question_1", "tool_name": "ask_question"},
    )
    fake_agent = _FakeAgent(events=[question_event])

    with (
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=None, creation_scope=None)
            ),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.get_tenant_context",
            return_value=("tenant-a", "auth0|user_123"),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.record_conversation_run_event_markers",
            new=AsyncMock(),
        ) as record_markers,
        patch("framework.services.root_agent_follow_up_service.build_call_id", return_value="follow_up_call"),
    ):
        result = await trigger_agent_follow_up(
            conversation_id="conv_123",
            prompt="Background job finished",
            seed_part_id="msg_seed",
            trigger_type="background_follow_up",
            trigger_display="Background task completed",
            call_id_prefix="agent_bg_follow_up",
            conversation_run_id="run_123",
        )

    assert result.skipped is False
    record_markers.assert_awaited_once_with(
        event=question_event,
        conversation_id="conv_123",
        user_id="auth0|user_123",
        run_id="run_123",
    )


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_ignores_nested_non_root_error_event():
    """An ERROR event scoped to a nested call (different call_id) is not the run's
    terminal failure and must not mark the follow-up as failed."""
    nested_error = Event.error(
        call_id="nested_tool_call",
        error_message="a tool failed but the run recovered",
        error_type="ToolError",
        root_call_id="follow_up_call",
    )
    fake_agent = _FakeAgent(events=[nested_error])

    with (
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=None, creation_scope=None)
            ),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
        patch("framework.services.root_agent_follow_up_service.build_call_id", return_value="follow_up_call"),
    ):
        result = await trigger_agent_follow_up(
            conversation_id="conv_123",
            prompt="Background job finished",
            seed_part_id="msg_seed",
            trigger_type="background_follow_up",
            trigger_display="Background task completed",
            call_id_prefix="agent_bg_follow_up",
        )

    assert result.skipped is False
    assert result.failed is False
    assert result.error is None


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_skips_existing_seed_before_history_rebuild(monkeypatch: pytest.MonkeyPatch):
    fake_agent = _FakeAgent()
    existing_seed = SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)
    rebuild_history = AsyncMock()
    reserve_seq = AsyncMock()
    add_user_message_part = AsyncMock()
    factory = AsyncMock(return_value=fake_agent)
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=None, creation_scope=None)),
    )
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=existing_seed),
    )
    monkeypatch.setattr(
        "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
        rebuild_history,
    )
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "reserve_conversation_part_seq_block",
        reserve_seq,
    )
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "add_user_message_part",
        add_user_message_part,
    )
    monkeypatch.setattr(
        "framework.agents.agent_factory.AgentFactory.create_from_db",
        factory,
    )

    result = await trigger_agent_follow_up(
        conversation_id="conv_123",
        prompt="User picked Plan A",
        seed_part_id="msg_seed",
        trigger_type="artifact_action_follow_up",
        trigger_display="Choice Card: choice selected",
        call_id_prefix="artifact_follow_up",
    )

    assert result.skipped is True
    rebuild_history.assert_not_awaited()
    reserve_seq.assert_not_awaited()
    add_user_message_part.assert_not_awaited()
    factory.assert_not_awaited()
    assert fake_agent.run_calls == []


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_skips_duplicate_seed_by_default():
    fake_agent = _FakeAgent()

    with (
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=None, creation_scope=None)
            ),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(return_value=[{"role": "user", "content": "Background job finished", SEQ_KEY: 7}]),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.add_user_message_part",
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
            call_id_prefix="artifact_follow_up",
        )

    assert result.skipped is True
    factory_mock.assert_not_awaited()
    assert fake_agent.run_calls == []


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_skips_completed_duplicate_seed_when_run_incomplete_enabled(
    monkeypatch: pytest.MonkeyPatch,
):
    fake_agent = _FakeAgent()
    existing_seed = SimpleNamespace(id="msg_seed", root_call_id="old_follow_up_call")
    rebuild_history = AsyncMock()
    reserve_seq = AsyncMock()
    add_user_message_part = AsyncMock()
    factory = AsyncMock(return_value=fake_agent)
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=None, creation_scope=None)),
    )
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=existing_seed),
    )
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation_parts",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    id="seg_old_response",
                    part_type=AGENT_TEXT_PART_TYPE,
                    status="completed",
                    completed_at=None,
                )
            ]
        ),
    )
    monkeypatch.setattr("framework.agents.agent.Agent._rebuild_llm_history_from_parts", rebuild_history)
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "reserve_conversation_part_seq_block",
        reserve_seq,
    )
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "add_user_message_part",
        add_user_message_part,
    )
    monkeypatch.setattr("framework.agents.agent_factory.AgentFactory.create_from_db", factory)

    result = await trigger_agent_follow_up(
        conversation_id="conv_123",
        prompt="Background job finished",
        seed_part_id="msg_seed",
        trigger_type="background_follow_up",
        trigger_display="Background task completed",
        call_id_prefix="agent_bg_follow_up",
        run_on_incomplete_duplicate_seed=True,
    )

    assert result.skipped is True
    rebuild_history.assert_not_awaited()
    reserve_seq.assert_not_awaited()
    add_user_message_part.assert_not_awaited()
    factory.assert_not_awaited()
    assert fake_agent.run_calls == []


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_runs_incomplete_duplicate_seed(monkeypatch: pytest.MonkeyPatch):
    fake_agent = _FakeAgent()
    existing_seed = SimpleNamespace(id="msg_seed", seq=7, root_call_id="old_follow_up_call")
    failed_response = SimpleNamespace(
        id="seg_failed_response",
        seq=8,
        part_type=AGENT_TEXT_PART_TYPE,
        status="failed_partial",
        completed_at=object(),
    )
    get_parts = AsyncMock(return_value=[existing_seed, failed_response])
    add_user_message_part = AsyncMock()
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=None, creation_scope=None)),
    )
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=existing_seed),
    )
    monkeypatch.setattr(root_agent_follow_up_service.ConversationService, "get_conversation_parts", get_parts)
    monkeypatch.setattr(
        "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
        AsyncMock(return_value=[{"role": "user", "content": "Background job finished", SEQ_KEY: 7}]),
    )
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "reserve_conversation_part_seq_block",
        AsyncMock(return_value=10),
    )
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "add_user_message_part",
        add_user_message_part,
    )
    monkeypatch.setattr(
        "framework.agents.agent_factory.AgentFactory.create_from_db",
        AsyncMock(return_value=fake_agent),
    )

    result = await trigger_agent_follow_up(
        conversation_id="conv_123",
        prompt="Background job finished",
        seed_part_id="msg_seed",
        trigger_type="background_follow_up",
        trigger_display="Background task completed",
        call_id_prefix="agent_bg_follow_up",
        root_call_id="old_follow_up_call",
        run_on_incomplete_duplicate_seed=True,
        run_kwargs={"selected_tools": []},
    )

    assert result.skipped is False
    add_user_message_part.assert_not_awaited()
    assert len(fake_agent.run_calls) == 1
    assert fake_agent.run_calls[0]["call_id"] == "old_follow_up_call"
    assert fake_agent.run_calls[0]["conversation_history"] == []
    assert fake_agent.run_calls[0]["history_preloaded"] is True
    assert fake_agent.run_calls[0]["selected_tools"] == []


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_can_continue_after_duplicate_seed():
    fake_agent = _FakeAgent()

    with (
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=None, creation_scope=None)
            ),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=AsyncMock(
                return_value=[
                    {
                        "role": "user",
                        "content": "<turn_context>now</turn_context>\n\nBackground job finished",
                        SEQ_KEY: 7,
                    }
                ]
            ),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(side_effect=_duplicate_part_error("msg_seed")),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.get_conversation_parts",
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
            trigger_type="background_follow_up",
            trigger_display="Background task completed",
            call_id_prefix="agent_bg_follow_up",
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


def _tag_for_seed(seed_part_id: str) -> str:
    return seed_part_id.rsplit("_", 1)[-1]


class _SerializedAgent:
    """Agent whose run records enter/exit so overlap on one conversation shows.

    The tag is derived from ``message_id`` (the seed part id) passed to ``run``,
    so a single shared patch set serves both gathered follow-up calls without
    concurrent ``mock.patch`` of the same global symbol.
    """

    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def run(self, **kwargs):  # type: ignore[override]
        tag = _tag_for_seed(kwargs["message_id"])
        self._events.append(f"run-enter-{tag}")
        await asyncio.sleep(0.02)
        self._events.append(f"run-exit-{tag}")
        if False:
            yield None


@contextlib.asynccontextmanager
async def _serialization_patches(events: list[str]):
    """One shared patch set for two gathered follow-up calls.

    ``message_id`` (the seed part id) is the only per-call distinguisher visible
    to ``Agent.run``, so the agent factory derives the tag from it. The seq
    reservation and seed insert append ordered events keyed on the seed id so a
    test can prove the second follow-up's critical section does not interleave
    with the first.
    """

    async def _reserve(_conversation_id, *, block_size):
        # Same-conversation callers share this; under the lock only one runs at a
        # time, so the order is deterministic per acquisition.
        events.append("reserve")
        return 10

    async def _add_user_message_part(**kwargs):
        events.append(f"seed-{_tag_for_seed(kwargs['part_id'])}")
        return SimpleNamespace(id=kwargs["part_id"], started_at=_SEED_STARTED_AT)

    async def _create_from_db(_agent_id: str):
        return _SerializedAgent(events)

    async def _rebuild(_conversation_id, *, parent_call_id):
        return []

    with (
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                side_effect=lambda conversation_id: SimpleNamespace(
                    agent_id=f"agent_{conversation_id}", scope_partition_key=None, creation_scope=None
                )
            ),
        ),
        patch(
            "framework.agents.agent.Agent._rebuild_llm_history_from_parts",
            new=_rebuild,
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=_reserve,
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=_add_user_message_part,
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=_create_from_db,
        ),
        patch(
            "framework.services.root_agent_follow_up_service.get_tenant_context",
            return_value=("tenant-a", "user-1"),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.prime_tenant_artifact_types_best_effort",
            new=AsyncMock(),
        ),
    ):
        yield


async def _run_follow_up(*, conversation_id: str, seed_part_id: str):
    return await trigger_agent_follow_up(
        conversation_id=conversation_id,
        prompt="Background job finished",
        seed_part_id=seed_part_id,
        trigger_type="background_follow_up",
        trigger_display="Background task completed",
        call_id_prefix="agent_bg_follow_up",
        run_on_duplicate_seed=True,
    )


@pytest.mark.asyncio
async def test_concurrent_follow_ups_on_one_conversation_serialize():
    """Two background completions firing at once on ONE conversation must run
    one follow-up turn fully before the next starts — no interleaved seq
    reservation, seed insert, or agent run. Both seeds are applied."""
    events: list[str] = []

    async with _serialization_patches(events):
        results = await asyncio.gather(
            _run_follow_up(conversation_id="conv-1", seed_part_id="msg_bg_a"),
            _run_follow_up(conversation_id="conv-1", seed_part_id="msg_bg_b"),
        )

    assert all(result.skipped is False for result in results)
    # Both follow-ups ran their full critical section.
    assert sorted(e for e in events if e.startswith("seed-")) == ["seed-a", "seed-b"]
    # No interleaving: each run-enter is immediately followed by its run-exit,
    # and a whole reserve/seed/run block completes before the next begins.
    first_seed = next(e for e in events if e.startswith("seed-"))
    first_tag = first_seed.split("-")[-1]
    second_tag = "b" if first_tag == "a" else "a"
    assert events == [
        "reserve",
        f"seed-{first_tag}",
        f"run-enter-{first_tag}",
        f"run-exit-{first_tag}",
        "reserve",
        f"seed-{second_tag}",
        f"run-enter-{second_tag}",
        f"run-exit-{second_tag}",
    ]


@pytest.mark.asyncio
async def test_follow_ups_on_different_conversations_are_not_blocked():
    """The lock is per-conversation: two different conversations overlap."""
    events: list[str] = []

    async with _serialization_patches(events):
        await asyncio.gather(
            _run_follow_up(conversation_id="conv-1", seed_part_id="msg_bg_a"),
            _run_follow_up(conversation_id="conv-2", seed_part_id="msg_bg_b"),
        )

    # Both runs are in-flight simultaneously: a run-enter appears before the
    # other's run-exit (impossible under a shared lock).
    enter_a = events.index("run-enter-a")
    enter_b = events.index("run-enter-b")
    exit_a = events.index("run-exit-a")
    exit_b = events.index("run-exit-b")
    assert enter_b < exit_a or enter_a < exit_b


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_runs_in_the_conversation_partition(monkeypatch: pytest.MonkeyPatch):
    from framework.conversation_scope import ConversationCreationScope, ConversationScopeSegment
    from framework.execution import runtime_partition

    scope = ConversationCreationScope(
        path=[
            ConversationScopeSegment(
                provider="directory", scope_type="account", scope_id="account-a", display_name="Original account"
            )
        ]
    )
    partition = runtime_partition.canonical_scope_partition(
        "tenant-a", [{"provider": "directory", "scopeType": "account", "scopeId": "account-a"}]
    )
    observed: list[tuple[str | None, str | None]] = []

    class _PartitionObservingAgent(_FakeAgent):
        async def run(self, **kwargs):  # type: ignore[override]
            assert runtime_partition.current_runtime_creation_scope("tenant-a", partition) == scope
            observed.append(
                (
                    runtime_partition.current_runtime_scope_partition(),
                    runtime_partition.current_personal_scope_partition(),
                )
            )
            async for event in super().run(**kwargs):
                yield event

    # Activated background work without a binding would fail closed; the conversation supplies it.
    monkeypatch.setattr(runtime_partition.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    with (
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_123", scope_partition_key=partition, creation_scope=scope)
            ),
        ),
        patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=AsyncMock(return_value=[])),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=_PartitionObservingAgent()),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.get_tenant_context",
            return_value=("tenant-a", "auth0|user_123"),
        ),
        patch(
            "framework.services.root_agent_follow_up_service.prime_tenant_artifact_types_best_effort",
            new=AsyncMock(),
        ),
    ):
        result = await trigger_agent_follow_up(
            conversation_id="conv_scoped",
            prompt="Continue the goal",
            seed_part_id="msg_seed",
            trigger_type="goal_progress_follow_up",
            trigger_display="Goal progress",
            call_id_prefix="goal_follow_up",
        )

    assert result.skipped is False
    assert observed == [(partition, partition)]
    with pytest.raises(runtime_partition.PersonalScopePartitionRequired):
        runtime_partition.current_personal_scope_partition()
