from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from agentflow_core import conversation_part_store
from agentflow_core.agents import root_agent_follow_up_service
from agentflow_core.agents.root_agent_follow_up_service import trigger_agent_follow_up
from agentflow_core.conversation_management.conversation_service import is_duplicate_conversation_part_error
from agentflow_core.database._sqlstate import PG_UNIQUE_VIOLATION
from agentflow_core.model_requests.message_seq import SEQ_KEY
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.executable import Event, EventType
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.root_turn import owned_root_turn, unbound_root_turn

# The hidden seed row's immutable timestamp. The follow-up run stamps its live
# ``<sent_at/>`` anchor from this exact value so the anchor a later rebuild
# renders from the same row is byte-identical.
_SEED_STARTED_AT = datetime(2026, 4, 20, 9, 0, 0)
_USER = canonical_test_user_id("auth0|user_123")
_GOAL_OWNER = canonical_test_user_id("auth0|goal_owner")


@pytest.fixture(autouse=True)
def _owned_root_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(root_agent_follow_up_service, "hold_root_turn", owned_root_turn)
    # This module mocks conversation/seed/agent storage. Its lease stays unbound,
    # and admission/settlement are observed at their actual storage boundaries.
    monkeypatch.setattr(root_agent_follow_up_service, "bind_root_turn", unbound_root_turn)
    monkeypatch.setattr(root_agent_follow_up_service, "get_tenant_context", lambda: ("tenant-a", _USER))
    monkeypatch.setattr(root_agent_follow_up_service, "prime_tenant_artifact_types_best_effort", AsyncMock())
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "create_run",
        AsyncMock(return_value=SimpleNamespace(id="run_fixture")),
    )
    monkeypatch.setattr(root_agent_follow_up_service, "settle_conversation_run", AsyncMock(return_value=None))


@pytest.fixture(autouse=True)
def _default_no_existing_follow_up_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=None),
    )


class _FakeAgent:
    def __init__(self, events: list[Event] | None = None) -> None:
        self.config = AgentConfig(id="agent_123", name="FollowUpFixture")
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
@pytest.mark.parametrize(
    ("conversation_run_id", "caller_guardrail_run_id"),
    [(None, None), (None, "run_foreign"), ("run_existing", "run_foreign")],
)
async def test_trigger_agent_follow_up_persists_hidden_seed_and_runs_agent(
    conversation_run_id, caller_guardrail_run_id
):
    fake_agent = _FakeAgent()

    with (
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    agent_id="agent_123", scope_partition_key=None, creation_scope=None, metadata={}
                )
            ),
        ),
        patch(
            "agentflow_core.conversations.history_rebuilder.rebuild",
            new=AsyncMock(return_value=[{"role": "assistant", "content": "Pick one.", SEQ_KEY: 7}]),
        ) as history_mock,
        patch(
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ) as add_user_mock,
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ) as factory_mock,
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.get_tenant_context",
            return_value=("tenant-a", _USER),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.prime_tenant_artifact_types_best_effort",
            new=AsyncMock(),
        ) as prime_artifact_types_mock,
        patch("agentflow_core.agents.root_agent_follow_up_service.build_call_id", return_value="follow_up_call"),
    ):
        result = await trigger_agent_follow_up(
            conversation_id="conv_123",
            prompt="User picked Plan A",
            seed_part_id="msg_seed",
            trigger_type="artifact_action_follow_up",
            trigger_display="Choice Card: choice selected",
            call_id_prefix="artifact_follow_up",
            extra_metadata={"artifact_id": "art_123"},
            conversation_run_id=conversation_run_id,
            run_kwargs={"guardrail_run_id": caller_guardrail_run_id},
        )

    assert result.seed_part_id == "msg_seed"
    assert result.skipped is False
    assert result.root_call_id == "follow_up_call"
    assert history_mock.await_args.args == ("conv_123",)
    assert history_mock.await_args.kwargs["parent_call_id"] is None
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
    assert run_kwargs["user_id"] == _USER
    # Guardrail audits link to the run the follow-up owns, never a caller-supplied one.
    create_run = root_agent_follow_up_service.ConversationService.create_run
    if conversation_run_id is None:
        create_run.assert_awaited_once()
        assert create_run.await_args.kwargs["message_id"] is None
        assert create_run.await_args.kwargs["user_id"] == _USER
        assert create_run.await_args.kwargs["root_call_id"] == "follow_up_call"
        expected_run_id = create_run.return_value.id
    else:
        create_run.assert_not_awaited()
        expected_run_id = conversation_run_id
    assert run_kwargs["guardrail_run_id"] == expected_run_id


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
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    agent_id="agent_123", scope_partition_key=None, creation_scope=None, metadata={}
                )
            ),
        ),
        patch(
            "agentflow_core.conversations.history_rebuilder.rebuild",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.get_tenant_context",
            return_value=("tenant-a", None),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.record_conversation_run_event_markers",
            new=AsyncMock(),
        ) as record_markers,
        patch("agentflow_core.agents.root_agent_follow_up_service.build_call_id", return_value="followup_call"),
    ):
        await trigger_agent_follow_up(
            conversation_id="conv_123",
            prompt="Continue the goal",
            seed_part_id="msg_seed",
            trigger_type="goal_progress",
            trigger_display="Continuing goal",
            call_id_prefix="goal_progress",
            conversation_run_id="run_123",
            run_user_id=_GOAL_OWNER,
        )

    assert fake_agent.run_calls[0]["user_id"] == _GOAL_OWNER
    record_markers.assert_awaited_once_with(
        event=question_event,
        conversation_id="conv_123",
        user_id=_GOAL_OWNER,
        run_id="run_123",
    )


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_marks_empty_history_as_preloaded():
    fake_agent = _FakeAgent()

    with (
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    agent_id="agent_123", scope_partition_key=None, creation_scope=None, metadata={}
                )
            ),
        ),
        patch(
            "agentflow_core.conversations.history_rebuilder.rebuild",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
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
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    agent_id="agent_123", scope_partition_key=None, creation_scope=None, metadata={}
                )
            ),
        ),
        patch(
            "agentflow_core.conversations.history_rebuilder.rebuild",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.get_tenant_context",
            return_value=("tenant-a", _USER),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.record_conversation_run_event_markers",
            new=AsyncMock(),
        ) as record_markers,
        patch("agentflow_core.agents.root_agent_follow_up_service.build_call_id", return_value="follow_up_call"),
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
        user_id=_USER,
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
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    agent_id="agent_123", scope_partition_key=None, creation_scope=None, metadata={}
                )
            ),
        ),
        patch(
            "agentflow_core.conversations.history_rebuilder.rebuild",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_agent),
        ),
        patch("agentflow_core.agents.root_agent_follow_up_service.build_call_id", return_value="follow_up_call"),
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
@pytest.mark.parametrize("completed_attempt", [False, True])
async def test_trigger_agent_follow_up_skips_existing_seed_before_history_rebuild(monkeypatch, completed_attempt):
    fake_agent = _FakeAgent()
    existing_seed = SimpleNamespace(id="msg_seed", root_call_id="original_root", started_at=_SEED_STARTED_AT)
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_completed_follow_up_root_call_id",
        AsyncMock(return_value="successful_attempt_root"),
    )
    rebuild_history = AsyncMock()
    reserve_seq = AsyncMock()
    add_user_message_part = AsyncMock()
    factory = AsyncMock(return_value=fake_agent)
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation",
        AsyncMock(
            return_value=SimpleNamespace(
                agent_id="agent_123", scope_partition_key=None, creation_scope=None, metadata={}
            )
        ),
    )
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=existing_seed),
    )
    monkeypatch.setattr(
        "agentflow_core.conversations.history_rebuilder.rebuild",
        rebuild_history,
    )
    monkeypatch.setattr(
        conversation_part_store,
        "reserve_conversation_part_seq_block",
        reserve_seq,
    )
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "add_user_message_part",
        add_user_message_part,
    )
    monkeypatch.setattr(
        "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
        factory,
    )

    result = await trigger_agent_follow_up(
        conversation_id="conv_123",
        prompt="User picked Plan A",
        seed_part_id="msg_seed",
        trigger_type="artifact_action_follow_up",
        trigger_display="Choice Card: choice selected",
        call_id_prefix="artifact_follow_up",
        run_on_incomplete_duplicate_seed=completed_attempt,
    )

    assert result.skipped is True
    assert result.root_call_id == ("successful_attempt_root" if completed_attempt else None)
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
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    agent_id="agent_123", scope_partition_key=None, creation_scope=None, metadata={}
                )
            ),
        ),
        patch(
            "agentflow_core.conversations.history_rebuilder.rebuild",
            new=AsyncMock(return_value=[{"role": "user", "content": "Background job finished", SEQ_KEY: 7}]),
        ),
        patch(
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(side_effect=_duplicate_part_error("msg_seed")),
        ),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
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

    assert result.skipped is True
    assert fake_agent.run_calls == []


@pytest.mark.asyncio
async def test_trigger_agent_follow_up_can_continue_after_duplicate_seed():
    fake_agent = _FakeAgent()

    with (
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    agent_id="agent_123", scope_partition_key=None, creation_scope=None, metadata={}
                )
            ),
        ),
        patch(
            "agentflow_core.conversations.history_rebuilder.rebuild",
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
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(side_effect=_duplicate_part_error("msg_seed")),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.get_conversation_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", seq=7, started_at=_SEED_STARTED_AT)),
        ),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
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
    assert fake_agent.run_calls[0]["user_turn_started_at"] == _SEED_STARTED_AT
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
        self.config = AgentConfig(id="agent_123", name="FollowUpFixture")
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

    async def _rebuild(_conversation_id, *, parent_call_id, min_seq, conversation):
        return []

    with (
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                side_effect=lambda conversation_id: SimpleNamespace(
                    agent_id=f"agent_{conversation_id}", scope_partition_key=None, creation_scope=None, metadata={}
                )
            ),
        ),
        patch(
            "agentflow_core.conversations.history_rebuilder.rebuild",
            new=_rebuild,
        ),
        patch(
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=_reserve,
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=_add_user_message_part,
        ),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
            new=_create_from_db,
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.get_tenant_context",
            return_value=("tenant-a", _USER),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.prime_tenant_artifact_types_best_effort",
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
async def test_trigger_agent_follow_up_runs_in_the_conversation_partition(monkeypatch: pytest.MonkeyPatch):
    from agentflow_core.conversation_scope import ConversationCreationScope, ConversationScopeSegment
    from agentflow_core.execution import runtime_partition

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
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    agent_id="agent_123", scope_partition_key=partition, creation_scope=scope, metadata={}
                )
            ),
        ),
        patch("agentflow_core.conversations.history_rebuilder.rebuild", new=AsyncMock(return_value=[])),
        patch(
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.ConversationService.add_user_message_part",
            new=AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
        ),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=_PartitionObservingAgent()),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.get_tenant_context",
            return_value=("tenant-a", _USER),
        ),
        patch(
            "agentflow_core.agents.root_agent_follow_up_service.prime_tenant_artifact_types_best_effort",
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


async def test_seed_removal_reads_only_the_addressed_part(monkeypatch):
    lookup = AsyncMock(return_value=SimpleNamespace(seq=20))
    monkeypatch.setattr(root_agent_follow_up_service.ConversationService, "get_conversation_part", lookup)
    monkeypatch.setattr(
        root_agent_follow_up_service.ConversationService,
        "get_conversation_parts",
        AsyncMock(side_effect=AssertionError("must not scan the conversation")),
    )
    history = [{"role": "user", "content": "kept", SEQ_KEY: 10}, {"role": "user", "content": "seed", SEQ_KEY: 20}]
    result = await root_agent_follow_up_service.remove_seed_part_from_history(
        conversation_id="conv_123",
        seed_part_id="msg_seed",
        history=history,
    )
    assert result == [history[0]]
    lookup.assert_awaited_once_with("msg_seed", conversation_id="conv_123")


def _background_follow_up_stubs(monkeypatch: pytest.MonkeyPatch, *, existing_run, active_attempts=()) -> _FakeAgent:
    """Stub storage around a background follow-up and return the root agent whose run it reaches."""
    service = root_agent_follow_up_service.ConversationService
    monkeypatch.setattr(
        service,
        "get_conversation",
        AsyncMock(
            return_value=SimpleNamespace(
                agent_id="agent_123", scope_partition_key=None, creation_scope=None, metadata={}
            )
        ),
    )
    monkeypatch.setattr(service, "has_active_foreground_run", AsyncMock(return_value=False))
    monkeypatch.setattr(service, "get_run", AsyncMock(return_value=existing_run))
    monkeypatch.setattr(service, "get_run_by_root_call_id", AsyncMock(return_value=existing_run))
    monkeypatch.setattr(service, "list_runs", AsyncMock(return_value=list(active_attempts)))
    monkeypatch.setattr(root_agent_follow_up_service, "build_call_id", lambda prefix: f"{prefix}_built")
    monkeypatch.setattr(conversation_part_store, "reserve_conversation_part_seq_block", AsyncMock(return_value=10))
    monkeypatch.setattr(
        service,
        "add_user_message_part",
        AsyncMock(return_value=SimpleNamespace(id="msg_seed", started_at=_SEED_STARTED_AT)),
    )
    monkeypatch.setattr("agentflow_core.conversations.history_rebuilder.rebuild", AsyncMock(return_value=[]))
    monkeypatch.setattr(root_agent_follow_up_service, "record_conversation_run_event_markers", AsyncMock())
    agent = _FakeAgent()
    monkeypatch.setattr(
        "agentflow_core.agents.agent_factory.AgentFactory.create_from_db", AsyncMock(return_value=agent)
    )
    return agent


async def _trigger_background(**kwargs):
    return await trigger_agent_follow_up(
        conversation_id="conv_bg",
        prompt="Continue",
        seed_part_id="msg_seed",
        trigger_type="child_notice",
        trigger_display="Child finished",
        call_id_prefix="bg",
        background=True,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_background_follow_up_adopts_its_open_run(monkeypatch: pytest.MonkeyPatch):
    open_run = SimpleNamespace(id="run_open", conversation_id="conv_bg", root_call_id="root_open", status="running")
    turn = _background_follow_up_stubs(monkeypatch, existing_run=open_run)

    result = await _trigger_background(conversation_run_id="run_open")

    assert result.root_call_id == "root_open"
    assert turn.run_calls[0]["call_id"] == "root_open"
    assert turn.run_calls[0]["guardrail_run_id"] == "run_open"
    root_agent_follow_up_service.ConversationService.create_run.assert_not_awaited()
    root_agent_follow_up_service.settle_conversation_run.assert_awaited_once_with(
        run_id="run_open", status="completed", error_info=None
    )


@pytest.mark.asyncio
async def test_background_follow_up_starts_a_new_attempt_after_a_terminal_run(monkeypatch: pytest.MonkeyPatch):
    yielded = SimpleNamespace(id="run_old", conversation_id="conv_bg", root_call_id="root_old", status="cancelled")
    turn = _background_follow_up_stubs(monkeypatch, existing_run=yielded)

    await _trigger_background(root_call_id="root_old")

    root_agent_follow_up_service.ConversationService.list_runs.assert_awaited_once()
    create_run = root_agent_follow_up_service.ConversationService.create_run
    create_run.assert_awaited_once()
    assert create_run.await_args.kwargs["message_id"] == "msg_seed"
    assert create_run.await_args.kwargs["root_call_id"] == "root_old_attempt_built"
    assert create_run.await_args.kwargs["metadata"]["execution_kind"] == "background"
    assert turn.run_calls[0]["call_id"] == "root_old_attempt_built"
    assert turn.run_calls[0]["guardrail_run_id"] == "run_fixture"
    root_agent_follow_up_service.settle_conversation_run.assert_awaited_once_with(
        run_id="run_fixture", status="completed", error_info=None
    )


@pytest.mark.asyncio
async def test_background_follow_up_defers_while_an_earlier_attempt_is_open(monkeypatch: pytest.MonkeyPatch):
    yielded = SimpleNamespace(id="run_old", conversation_id="conv_bg", root_call_id="root_old", status="cancelled")
    turn = _background_follow_up_stubs(monkeypatch, existing_run=yielded, active_attempts=[SimpleNamespace()])

    with pytest.raises(root_agent_follow_up_service.BackgroundTurnDeferred):
        await _trigger_background(conversation_run_id="run_old")

    assert turn.run_calls == []
    root_agent_follow_up_service.settle_conversation_run.assert_awaited_once_with(
        run_id="run_old", status="cancelled", error_info=None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing_run", "message"),
    [
        (None, "no longer exists"),
        (SimpleNamespace(id="run_x", conversation_id="other", root_call_id="r", status="running"), "another"),
    ],
)
async def test_background_follow_up_rejects_a_foreign_or_missing_run(monkeypatch, existing_run, message):
    turn = _background_follow_up_stubs(monkeypatch, existing_run=existing_run)

    with pytest.raises(ValueError, match=message):
        await _trigger_background(conversation_run_id="run_x")

    assert turn.run_calls == []
