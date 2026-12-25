"""Every conversation writer emits seqs only from a block it owns.

Real background children on a disposable, bootstrapped tenant: the root agent
and ``ResearchAgent`` run their production turn loops, background children run
on an in-process ``BatchJobWorker``, child-to-parent wakes and completion
follow-ups run through the outbox, and the only stand-in is the model provider,
served over HTTP by a scripted Anthropic Messages endpoint.

The contracts pinned here:

- a dispatching parent never writes inside a child's reserved block, whether
  siblings are dispatched in one batch or in separate turns;
- asynchronous parent and child messages retain their conversation scope;
- a child's reply orders after the parent message it answers, at the next safe
  boundary or in an ordinary subsequent turn;
- a duplicate part seq fails loudly instead of being silently re-sequenced.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
import logging
import re
from typing import Any
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from agentflow_core import conversation_part_store
from agentflow_core.agents.response_write_fences import standalone_conversation_writer
from agentflow_core.agents.root_agent_follow_up_service import trigger_agent_follow_up
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import get_user_id
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from agentflow_core.database.connection import tenant_context
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.integration.tools.background_children import (
    SETTLE_TIMEOUT_SECONDS,
    TASK_ID_RE,
    BackgroundChildren,
    ProviderCall,
    ToolUse,
    background_children,
    block_text,
)

pytestmark = [pytest.mark.integration]

_BLOCK_SIZE = conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE


@dataclass
class SeqHarness:
    children: BackgroundChildren
    concurrent_writes: list[str] = field(default_factory=list)

    async def write_concurrently(self, _call: ProviderCall) -> None:
        """Another writer reserves and persists a row while the calling agent is mid-run.

        A child message, a wake or an artifact event would. The agent's next
        rows must still come from a block it owns, so they can never land on
        this one.
        """
        part_id = f"concurrent_{uuid.uuid4().hex[:12]}"
        async with tenant_context(self.children.tenant):
            await SystemEventStore.add_system_event_part(
                conversation_id=self.children.conversation_id,
                content="concurrent writer",
                part_id=part_id,
                parent_call_id="concurrent_writer_scope",
            )
        self.concurrent_writes.append(part_id)

    async def root_turn(self, prompt: str) -> None:
        result = await trigger_agent_follow_up(
            conversation_id=self.children.conversation_id,
            prompt=prompt,
            seed_part_id=f"seq_test_{uuid.uuid4().hex[:12]}",
            trigger_type="seq_ownership_test",
            trigger_display="Seq ownership test",
            call_id_prefix="seq_test",
            run_kwargs={"persist_trace_phases": True},
        )
        assert not result.failed, result.error

    def assert_clean(self, logs: pytest.LogCaptureFixture) -> None:
        """No scripted provider call failed and no writer hit or masked a seq collision."""
        assert self.children.provider.script_errors == []
        assert self.concurrent_writes
        collisions = [
            record.getMessage()
            for record in logs.records
            if getattr(record, "event", None) == "conversation.seq_collision"
            or "recovered from duplicate conversation seq" in record.getMessage()
        ]
        assert collisions == []


def _agent_texts(parts: list[ConversationPartData], scope_call_id: str) -> list[ConversationPartData]:
    return [
        part
        for part in parts
        if part.part_type == AGENT_TEXT_PART_TYPE and part.parent_call_id == scope_call_id and part.content
    ]


def _completed_children(parts: list[ConversationPartData], expected: int) -> bool:
    responses = [part for part in parts if part.part_type == "sub_agent_response" and part.status == "completed"]
    return len(responses) >= expected


def _assert_children_own_their_blocks(parts: list[ConversationPartData], child_call_ids: list[str]) -> None:
    """Each child's reserved block holds only rows written inside that child's own scope.

    The parent's ``sub_agent_request`` row for a child is the parent's write,
    so it must sit in the parent's block, never inside the child's.
    """
    for child_call_id in child_call_ids:
        scope = {child_call_id}
        for part in parts:
            if part.parent_call_id in scope and part.call_id is not None:
                scope.add(part.call_id)
        delegated_query = min(
            (part for part in parts if part.part_type == "user" and part.parent_call_id == child_call_id),
            key=lambda part: part.seq,
        )
        continued = any(
            part.call_id == child_call_id
            and part.part_type == "sub_agent_request"
            and "continued_from_task_id" in part.extra_metadata
            for part in parts
        )
        block = (
            range(delegated_query.seq + 1, delegated_query.seq + _BLOCK_SIZE - 1)
            if continued
            else range(delegated_query.seq, delegated_query.seq + _BLOCK_SIZE)
        )
        intruders = [
            (part.seq, part.part_type, part.parent_call_id, part.call_id)
            for part in parts
            if part.seq in block and part.parent_call_id not in scope
        ]
        assert intruders == [], f"rows written inside child {child_call_id}'s block: {intruders}"


def _task_message_requests(parts: list[ConversationPartData]) -> dict[str, ConversationPartData]:
    return {
        part.call_id: part
        for part in parts
        if part.part_type == "tool_request"
        and part.tool_name == "message_agent"
        and part.input_data["recipient"]["type"] == "task"
    }


def _task_message_outputs(parts: list[ConversationPartData]) -> list[dict[str, Any]]:
    requests = _task_message_requests(parts)
    return [
        part.output_data
        for part in parts
        if part.part_type == "tool_response" and part.call_id in requests and isinstance(part.output_data, dict)
    ]


@pytest.fixture
def framework_logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """Capture ``agent_framework`` records; that logger does not propagate to the root handler."""
    framework_logger = logging.getLogger("agent_framework")
    framework_logger.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.WARNING)
    try:
        yield caplog
    finally:
        framework_logger.removeHandler(caplog.handler)


@pytest_asyncio.fixture
async def seq_harness(monkeypatch: pytest.MonkeyPatch, prepared_catalog) -> AsyncIterator[Callable[[Any], Any]]:
    """Yield a factory that starts the scripted provider, the worker and a conversation."""
    async with background_children(monkeypatch, prepared_catalog) as start_children:

        async def start(script: Callable[[ProviderCall], Any]) -> SeqHarness:
            children = await start_children(script)
            harness = SeqHarness(children)
            children.provider.before_reply = harness.write_concurrently
            return harness

        yield start


_COLORS = {"CHILD_1": "blue", "CHILD_2": "green", "CHILD_3": "red"}


def _ask_parent(marker: str) -> ToolUse:
    return ToolUse("ResearchAgent", {"message": f"{marker}: ask the parent which color to use", "blocking": False})


def _conversation_reply_script(
    dispatch: Callable[[ProviderCall], list[str | ToolUse] | None],
) -> Callable[[ProviderCall], Any]:
    """Children ask, then receive ordinary input in their current or next turn.

    ``dispatch`` returns the root's dispatching tool calls for a request, or
    ``None`` when the root is not dispatching (wakes and completion follow-ups).
    """

    def script(call: ProviderCall) -> list[str | ToolUse]:
        results = call.last_tool_results()
        if call.agent == "ResearchAgent":
            feedback = call.last_user_text().strip()
            color = next((color for color in _COLORS.values() if re.search(rf"\b{color}\b", feedback)), None)
            if color is not None:
                return [f"done: {color}"]
            if "message_agent" in results:
                return ["Draft ready for feedback."]
            task = call.last_user_text()
            positions = {marker: task.rfind(f"{marker}: ask the parent") for marker in _COLORS}
            child = max(positions, key=lambda marker: positions[marker])
            assert positions[child] >= 0, repr(task)
            return [
                ToolUse(
                    "message_agent",
                    {
                        "recipient": {"type": "parent"},
                        "message": f"Which color for {child}?",
                    },
                )
            ]
        planned = dispatch(call)
        if planned is not None:
            return planned
        answered = {
            block["input"]["recipient"]["task_id"]
            for message in call.messages
            if message["role"] == "assistant" and isinstance(message["content"], list)
            for block in message["content"]
            if block.get("type") == "tool_use"
            and block.get("name") == "message_agent"
            and block["input"]["recipient"]["type"] == "task"
        }
        prompt = "\n".join(block_text(message["content"]) for message in call.messages if message["role"] == "user")
        notices = re.findall(r"<sub_agent_message\b[^>]*>.*?</sub_agent_message>", prompt, flags=re.DOTALL)
        replies = {}
        for notice in notices:
            child = next((marker for marker in _COLORS if f"Which color for {marker}?" in notice), None)
            if child is None:
                continue  # Progress notices do not request a color decision.
            task_id = TASK_ID_RE.search(notice)
            assert task_id is not None, notice
            if task_id.group(1) not in answered:
                replies[task_id.group(1)] = ToolUse(
                    "message_agent",
                    {
                        "recipient": {"type": "task", "task_id": task_id.group(1)},
                        "message": _COLORS[child],
                    },
                )
        if replies:
            # Intake can provide several user receipts, followed by tool results or
            # progress. The model sees all of them, including its prior reply calls.
            return list(replies.values())
        if results:
            return ["noted"]
        return ["ack"]

    return script


def _assert_conversation_replies(parts: list[ConversationPartData], child_call_ids: list[str]) -> None:
    outputs = _task_message_outputs(parts)
    assert len(outputs) == 3
    assert all(output["sent"] is True for output in outputs)
    replies = [
        part
        for part in parts
        if part.part_type == "user" and part.extra_metadata.get("message_kind") == "parent_agent_message"
    ]
    assert sorted(part.content for part in replies) == sorted(_COLORS.values())
    answers = [
        part
        for part in parts
        if part.part_type == AGENT_TEXT_PART_TYPE
        and part.parent_call_id in child_call_ids
        and part.content.startswith("done: ")
    ]
    assert sorted(part.content for part in answers) == sorted(f"done: {color}" for color in _COLORS.values())
    for reply in replies:
        answer = next(part for part in answers if part.content == f"done: {reply.content}")
        assert answer.parent_call_id == reply.parent_call_id and answer.seq > reply.seq


async def test_children_dispatched_together_and_in_a_later_turn_keep_disjoint_blocks(seq_harness, framework_logs):
    """One root run dispatches two children in one batch and a third from its next model turn.

    Each child asks the parent and receives an asynchronous reply. Fails when the dispatching parent writes into a
    sibling's block, when it keeps writing from the end of a child's block (a range the next sibling's reservation
    is handed), when the follow-up wake run writes past its reservation, or when a child writes its answer before
    the message it answers.
    """
    together, later = list(_COLORS)[:2], list(_COLORS)[2]

    def dispatch(call: ProviderCall) -> list[str | ToolUse] | None:
        results = call.last_tool_results()
        if not results and "START" in call.last_user_text():
            return [_ask_parent(marker) for marker in together]
        if set(results) != {"ResearchAgent"}:
            return None
        dispatched = sum(
            1
            for message in call.messages
            if message["role"] == "assistant" and isinstance(message["content"], list)
            for block in message["content"]
            if block.get("type") == "tool_use" and block["name"] == "ResearchAgent"
        )
        return [_ask_parent(later)] if dispatched == len(together) else None

    harness = await seq_harness(_conversation_reply_script(dispatch))
    await harness.root_turn("START")
    await harness.children.wait_for(
        lambda parts: (
            _completed_children(parts, 3)
            and len(_task_message_outputs(parts)) == 3
            and sum(
                part.part_type == AGENT_TEXT_PART_TYPE
                and part.parent_call_id is not None
                and (part.content or "").startswith("done: ")
                for part in parts
            )
            == 3
        ),
        "three completed children, three answered parent messages and three final replies",
    )
    await drain_background_tasks()

    parts = await harness.children.parts()
    child_call_ids = await harness.children.child_call_ids()
    dispatches = [
        part
        for part in parts
        if part.part_type == "sub_agent_request" and "continued_from_task_id" not in part.extra_metadata
    ]
    assert len(dispatches) == 3
    _assert_conversation_replies(parts, child_call_ids)
    _assert_children_own_their_blocks(parts, child_call_ids)
    harness.assert_clean(framework_logs)


async def test_turn_boundary_reply_orders_after_the_injected_parent_message(seq_harness, framework_logs):
    """An asynchronous parent message is read at the child's turn boundary.

    The child's answer must sort after that injected row; it fails when the
    child keeps writing from its dispatch block.
    """
    parent_message_sent = asyncio.Event()

    async def script(call: ProviderCall) -> list[str | ToolUse]:
        results = call.last_tool_results()
        if call.agent == "ResearchAgent":
            if call.follows_own_reply or "done: red" in call.all_text():
                return ["finished"]
            if "use red" in call.last_user_text():
                return ["done: red"]
            if "message_agent" in results:
                # Hold the child's next model call until the parent's message
                # is persisted, so the following turn boundary injects it.
                await asyncio.wait_for(parent_message_sent.wait(), SETTLE_TIMEOUT_SECONDS)
                return [ToolUse("search_current_conversation", {"query": "seq test"})]
            if "search_current_conversation" in results:
                return ["no guidance arrived"]
            return [ToolUse("message_agent", {"recipient": {"type": "parent"}, "message": "Starting the task."})]
        if "message_agent" in results:
            parent_message_sent.set()
            return ["sent"]
        if results:
            return ["noted"]
        prompt = call.last_user_text()
        if "<sub_agent_message" in prompt:
            task_id = TASK_ID_RE.search(prompt)
            assert task_id is not None, prompt
            return [
                ToolUse(
                    "message_agent",
                    {"recipient": {"type": "task", "task_id": task_id.group(1)}, "message": "use red"},
                )
            ]
        if "START" in prompt:
            return [ToolUse("ResearchAgent", {"message": "CHILD_B: start, then follow guidance", "blocking": False})]
        return ["ack"]

    harness = await seq_harness(script)
    await harness.root_turn("START")
    await harness.children.wait_for(lambda parts: _completed_children(parts, 1), "the completed child")
    await drain_background_tasks()

    parts = await harness.children.parts()
    (child_call_id,) = await harness.children.child_call_ids()
    injected = next(
        part
        for part in parts
        if part.part_type == "user" and part.parent_call_id == child_call_id and part.content == "use red"
    )
    answer = next(part for part in _agent_texts(parts, child_call_id) if part.content == "done: red")
    assert answer.seq > injected.seq
    scope = [part for part in parts if part.parent_call_id == child_call_id]
    assert scope.index(injected) < scope.index(answer)
    _assert_children_own_their_blocks(parts, [child_call_id])
    harness.assert_clean(framework_logs)


async def test_a_duplicate_part_seq_fails_loudly(seq_harness, framework_logs):
    """A writer that reuses a taken seq gets the integrity error and a collision event, never a new seq."""
    harness = await seq_harness(lambda _call: ["unused"])
    async with standalone_conversation_writer(
        conversation_id=harness.children.conversation_id,
        call_id="root_call",
        parent_call_id=None,
        user_id=get_user_id(),
        message_id=None,
        agent_id=get_agent_id(),
    ) as run:
        seq = await conversation_part_store.reserve_conversation_part_seq_block(
            harness.children.conversation_id, block_size=1
        )
        await ExecutionService.record_agent_text_segment(
            conversation_id=harness.children.conversation_id,
            call_id="root_call",
            parent_call_id=None,
            root_call_id="root_call",
            content="first writer",
            seq=seq,
        )

        with pytest.raises(IntegrityError):
            await ExecutionService.record_agent_text_segment(
                conversation_id=harness.children.conversation_id,
                call_id="root_call",
                parent_call_id=None,
                root_call_id="root_call",
                content="second writer",
                seq=seq,
            )
        assert run is not None
        assert await settle_conversation_run(run_id=run.id, status="failed") is None

    parts = await harness.children.parts()
    assert [part.content for part in parts] == ["first writer"]
    assert [getattr(record, "event", None) for record in framework_logs.records].count(
        "conversation.seq_collision"
    ) == 1
