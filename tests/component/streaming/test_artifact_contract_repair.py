"""A reply that breaks the artifact presentation contract gets one repair turn.

Production defect (paid eval ``eval_a473055fd8b84555b451f3d3``): a model wrote
``<artifact ref="art_email_draft" />`` for an artifact it never created, or a
marker in a slightly different form. The artifact middleware raised
``ArtifactPresentationContractError`` mid-stream, the whole run ended as an
``internal_error`` and the user saw "Agent run failed" instead of an answer.

The real agent turn loop runs against ``MockLLMService`` with the real
``ArtifactMiddleware``; only the artifact lookup (no such artifact) and the
durable ``agent_text`` row store are in-memory. The row store is stateful, so
the rows the discarded reply wrote, the supersede, and the active read are the
same rows.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.agent import Agent
from framework.database.base import ConversationPartData
from framework.database.connection import tenant_context
from framework.models.executable import Event, EventType
from framework.services import ServiceRegistry
from framework.services.outbox_handler_names import HANDLER_RECORD_AGENT_TEXT_SEGMENT
from framework.services.timeline_service import TimelineBuilder
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.nonpersistent_agent import (
    no_prompt_block_sources,  # noqa: F401
    nonpersistent_agent_admission,
)
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.usefixtures("no_prompt_block_sources")]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


class _DurableRowStore:
    """Stateful in-memory stand-in for the durable ``agent_text`` rows the agent writes.

    Backs ``ExecutionService.begin_assistant_message_state``, ``checkpoint_assistant_message_state`` and
    ``supersede_assistant_message_state``. ``active_rows`` applies the ``active_parts_filter()`` predicate.
    """

    def __init__(self) -> None:
        self.rows: dict[str, ConversationPartData] = {}

    async def begin(
        self,
        *,
        conversation_id: str,
        call_id: str,
        parent_call_id: str | None,
        root_call_id: str | None,
        seq: int,
        part_id: str,
        content: str = "",
        extra_metadata: dict[str, Any] | None = None,  # noqa: ARG002
        started_at: Any = None,  # noqa: ARG002
        stream_state: str = "streaming",
    ) -> ConversationPartData:
        assert part_id not in self.rows, f"durable row {part_id} created twice"
        row = ConversationPartData(
            id=part_id,
            conversation_id=conversation_id,
            part_type="agent_text",
            seq=seq,
            content=content,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            started_at=utc_now_naive(),
            status=stream_state,
        )
        self.rows[part_id] = row
        return row

    async def checkpoint(
        self,
        *,
        part_id: str,
        content: str,
        stream_state: str = "streaming",
        error_info: dict[str, Any] | None = None,  # noqa: ARG002
        extra_metadata: dict[str, Any] | None = None,
        completed_at: Any = None,  # noqa: ARG002
    ) -> ConversationPartData | None:
        row = self.rows.get(part_id)
        if row is None:
            return None
        update: dict[str, Any] = {"content": content, "status": stream_state}
        if extra_metadata is not None:
            update["extra_metadata"] = {**row.extra_metadata, **extra_metadata}
        updated = row.model_copy(update=update)
        self.rows[part_id] = updated
        return updated

    async def supersede(self, part_id: str) -> ConversationPartData | None:
        row = self.rows.get(part_id)
        if row is None:
            return None
        updated = row.model_copy(update={"replaced_at": utc_now_naive()})
        self.rows[part_id] = updated
        return updated

    def all_rows(self) -> list[ConversationPartData]:
        return sorted(self.rows.values(), key=lambda p: (p.seq, p.id))

    def active_rows(self) -> list[ConversationPartData]:
        return [p for p in self.all_rows() if p.replaced_at is None and p.status != "pending_reflection"]

    def replaced_rows(self) -> list[ConversationPartData]:
        return [p for p in self.all_rows() if p.replaced_at is not None]


class _DraftAgent(Agent):
    """Real agent whose turn loop runs against ``MockLLMService``."""

    def __init__(self, *, llm_service: Any) -> None:
        super().__init__(
            name="DraftAgent",
            max_turns=6,
            llm_service=llm_service,
            llm_config={"model": "openai/gpt-5.4"},
        )


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _DurableRowStore:
    """Route durable assistant-row writes through one stateful store."""
    s = _DurableRowStore()

    async def _outboxed_begin(handler_name: str, payload: dict[str, Any]) -> str:
        assert handler_name == HANDLER_RECORD_AGENT_TEXT_SEGMENT
        await s.begin(
            conversation_id=payload["conversation_id"],
            call_id=payload["call_id"],
            parent_call_id=payload.get("parent_call_id"),
            root_call_id=payload.get("root_call_id"),
            seq=payload["seq"],
            part_id=payload["part_id"],
            content=payload["content"],
            extra_metadata=payload.get("extra_metadata"),
            started_at=payload.get("started_at"),
        )
        return "outbox_durable_begin"

    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", _outboxed_begin)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", s.begin)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", s.checkpoint)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.supersede_assistant_message_state", s.supersede)
    return s


@pytest.fixture(autouse=True)
def _reset_services():
    original = ServiceRegistry._services.copy()
    ServiceRegistry._services.clear()
    yield
    ServiceRegistry._services.clear()
    ServiceRegistry._services.update(original)


def _persistence_patches():
    """No-DB stubs for side-channels that are not the durable text row."""
    return (
        patch("framework.agents.agent.ExecutionService.record_agent_text_segment", new=AsyncMock(return_value=None)),
        patch(
            "framework.agents.agent.ExecutionService.record_agent_reasoning_segment", new=AsyncMock(return_value=None)
        ),
        patch("framework.agents.agent.ExecutionService.log_execution_metrics", new=AsyncMock(return_value=None)),
        patch(
            "framework.agents.agent.ConversationService.get_pending_conversation_inputs", new=AsyncMock(return_value=[])
        ),
    )


def _timeline_assistant_texts(store: _DurableRowStore) -> list[str]:
    """Assistant message contents the real ``TimelineBuilder`` renders from the active rows."""
    messages = TimelineBuilder(store.active_rows(), []).build()
    return [m["content"] for m in messages if m["role"] == "assistant"]


_NONEXISTENT_REF_REPLY = 'Here is a draft email about the Q2 review: <artifact ref="art_email_draft" />'
_MALFORMED_REF_REPLY = "Adams Group's health score is 58, yellow with medium churn risk. <artifact id=art_health />"
_REPAIRED_REPLY = "Subject: Q2 review next week. Hi John, can we meet Tuesday to walk through the Q2 numbers?"


async def _run(llm: MockLLMService) -> list[Event]:
    async with tenant_context("tenant-a"):
        agent = _DraftAgent(llm_service=llm)
        events: list[Event] = []
        p1, p2, p3, p4 = _persistence_patches()
        with (
            nonpersistent_agent_admission(),
            p1,
            p2,
            p3,
            p4,
            patch(
                "framework.streaming.artifact_middleware.ArtifactService.present_artifact",
                new=AsyncMock(side_effect=lambda artifact_id, **_kwargs: artifact_id),
            ),
            patch(
                "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
                new=AsyncMock(return_value=None),
            ),
        ):
            async for event in agent.run(
                input="Draft an email to john.carter@example.com about the Q2 review meeting next week.",
                stream=True,
                verbose=True,
                call_id="root_call",
                conversation_id="conv_artifact_contract",
                conversation_history=[],
                history_preloaded=True,
            ):
                events.append(event)
        return events


def _root_terminal(events: list[Event]) -> Event:
    terminals = [e for e in events if e.call_id == "root_call" and e.type in (EventType.END, EventType.ERROR)]
    assert len(terminals) == 1, terminals
    return terminals[0]


@pytest.mark.asyncio
async def test_nonexistent_artifact_reference_is_repaired_with_the_error_fed_back(store: _DurableRowStore):
    """The model sees the contract error and its corrected reply completes the run."""
    llm = MockLLMService(responses=[_NONEXISTENT_REF_REPLY, _REPAIRED_REPLY])

    events = await _run(llm)

    terminal = _root_terminal(events)
    assert terminal.type == EventType.END
    assert terminal.content["result"] == _REPAIRED_REPLY
    assert llm.call_count == 2
    repair_messages = llm.calls_made[1]["messages"]
    assert repair_messages[:-1] == llm.calls_made[0]["messages"]
    feedback = repair_messages[-1]
    assert feedback["role"] == "system"
    assert "art_email_draft" in feedback["content"]


@pytest.mark.asyncio
async def test_discarded_reply_is_not_part_of_the_answer(store: _DurableRowStore):
    """The violating reply streamed its prose; neither its row nor its text reaches the answer."""
    llm = MockLLMService(responses=[_MALFORMED_REF_REPLY, _REPAIRED_REPLY])

    events = await _run(llm)

    terminal = _root_terminal(events)
    assert terminal.type == EventType.END
    assert terminal.content["result"] == _REPAIRED_REPLY
    assert [(row.content, row.status) for row in store.replaced_rows()] == [
        ("Adams Group's health score is 58, yellow with medium churn risk. ", "failed_partial")
    ]
    assert [(row.content, row.status) for row in store.active_rows()] == [(_REPAIRED_REPLY, "completed")]
    assert _timeline_assistant_texts(store) == [_REPAIRED_REPLY]


@pytest.mark.asyncio
async def test_repeated_contract_violation_fails_as_generation_failure(store: _DurableRowStore):
    """One repair only: a second violating reply fails the run with an honest category."""
    llm = MockLLMService(responses=[_NONEXISTENT_REF_REPLY, _MALFORMED_REF_REPLY, _REPAIRED_REPLY])

    events = await _run(llm)

    terminal = _root_terminal(events)
    assert terminal.type == EventType.ERROR
    content: dict[str, Any] = terminal.content
    assert (content["error_type"], content["error_category"], content["retryable"]) == (
        "ArtifactPresentationContractError",
        "generation_failed",
        True,
    )
    assert llm.call_count == 2
