"""Prior sub-agent memory never includes a running same-named sibling.

Drives the production dispatch path (``ToolExecutor`` non-blocking delegation)
and the production background runner (``process_sub_agent_job``) on a
disposable tenant database. Turn one dispatches a background child, which is
still running when turn two dispatches a same-named background sibling. The
sibling's scoped history (persisted on its job and handed to its first provider
request) must not contain the running child's delegated task. Once the first
child finishes, a blocking call of the same sub-agent remembers it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
from typing import Any
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.batch.job_store import get_job, parse_job_metadata
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import (
    build_internal_proxy_principal,
    clear_context,
    get_auth_principal,
    set_auth_principal,
    set_tenant_context,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from agentflow_core.database.outbox_contract import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution_contract import build_execution_part_id
from agentflow_core.models.executable import Event, EventType, ExecutionContext
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.utils.kwargs_utils import build_call_id
from agentflow_core.utils.principal_ref import canonical_principal_id
from agentflow_core.workers.background_execution import process_sub_agent_job
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.utils.agent_dispatch import execute_agent_sub_agent

pytestmark = [pytest.mark.integration]

_TASK_A = "Task A: summarize the BLUEFIN quarterly filing."
_ANSWER_A = "BLUEFIN filing summarized."
_TASK_B = "Task B: list the REDWOOD board members."


class _GatedResearchSubAgent(SubAgent):
    """Records each run's scoped history, then answers once its task's gate opens.

    The answer is persisted in the child's own scope, as the agent loop does, so
    a later invocation can remember it.
    """

    def __init__(self, name: str):
        super().__init__(name=name, description="Research sub-agent for sibling memory tests")
        self.received: dict[str, list[dict[str, Any]]] = {}
        self.started: dict[str, asyncio.Event] = {}
        self.gates: dict[str, asyncio.Event] = {}

    def gate(self, task: str) -> asyncio.Event:
        return self.gates.setdefault(task, asyncio.Event())

    def started_event(self, task: str) -> asyncio.Event:
        return self.started.setdefault(task, asyncio.Event())

    async def run(self, input: str, **kwargs) -> AsyncIterator[Event]:  # type: ignore[override]
        task = json.loads(input)["message"] if input.startswith("{") else input
        self.received[task] = list(kwargs.get("conversation_history") or [])
        self.started_event(task).set()
        gate = self.gates.get(task)
        if gate is not None:
            await gate.wait()
        answer = _ANSWER_A if task == _TASK_A else f"done: {task}"
        call_id = str(kwargs["call_id"])
        await ExecutionService.record_agent_text_segment(
            conversation_id=kwargs["conversation_id"],
            call_id=call_id,
            parent_call_id=call_id,
            root_call_id=kwargs.get("root_call_id"),
            content=answer,
            seq=kwargs["initial_seq"],
        )
        yield Event.delta(
            call_id=call_id,
            content=answer,
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=kwargs.get("root_call_id"),
        )
        yield Event.end(
            call_id=call_id,
            result=answer,
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=kwargs.get("root_call_id"),
        )


def _history_text(history: list[dict[str, Any]]) -> str:
    return " ".join(str(message.get("content") or "") for message in history)


def _assistant_tool_call(*, tool_name: str, call_id: str, message: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": tool_name, "arguments": json.dumps({"message": message, "blocking": False})},
            }
        ],
    }


async def _dispatch_background(
    master: Agent,
    *,
    context: ExecutionContext,
    tool_name: str,
    call_id: str,
    message: str,
) -> None:
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )
    tool_call = {
        "id": call_id,
        "type": "function",
        "function": {"name": tool_name, "arguments": json.dumps({"message": message, "blocking": False})},
    }
    principal = get_auth_principal()
    assert principal is not None
    async with standalone_conversation_writer(
        conversation_id=context.conversation_id,
        call_id=context.call_id,
        parent_call_id=context.parent_call_id,
        user_id=principal.user_id,
        message_id=context.message_id,
        agent_id=master._db_agent_id,
    ) as run:
        assert run is not None
        with bind_response_root(context.call_id):
            events = [event async for event in executor.execute(tool_calls=[tool_call], context=context, content="")]
            assert not any(event.type == EventType.ERROR for event in events), events
            assert await settle_conversation_run(run_id=run.id, status="completed") is None


async def _job_payload(conversation_id: str, call_id: str) -> dict[str, Any]:
    job = await get_job(sub_agent_async_job_id(conversation_id, call_id))
    assert job is not None, f"background job for {call_id} was not created"
    return parse_job_metadata(job)["config"]


async def _run_background_job(sub_agent: SubAgent, conversation_id: str, call_id: str) -> None:
    """Run a queued background job exactly as the batch worker hands it to the runner."""
    payload = await _job_payload(conversation_id, call_id)
    await process_sub_agent_job(
        sub_agent_async_job_id(conversation_id, call_id),
        sub_agent=sub_agent,
        raw_args=payload["raw_args"],
        tool_call_id=payload["tool_call_id"],
        tool_name=payload["tool_name"],
        conversation_id=payload["conversation_id"],
        message_id=payload["message_id"],
        parent_call_id=payload["parent_call_id"],
        root_call_id=payload["root_call_id"],
        scoped_history=payload["scoped_history"],
        depth=payload["depth"],
        initial_seq=payload["initial_seq"],
    )


async def _request_status(conversation_id: str, call_id: str) -> str | None:
    db = await get_database()
    part = await ConversationPartReadStore(db).get_conversation_part(build_execution_part_id(conversation_id, call_id))
    assert part is not None, f"sub_agent_request row for {call_id} is missing"
    return part.status


async def _wait_for_status(conversation_id: str, call_id: str, status: str) -> None:
    for _ in range(200):
        if await _request_status(conversation_id, call_id) == status:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"{call_id} never reached status {status!r}; last {await _request_status(conversation_id, call_id)!r}"
    )


@pytest.fixture
async def _background_identity(processing_tenant: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    configure_test_internal_proxy(monkeypatch)
    set_tenant_context(processing_tenant)
    user_id = canonical_principal_id(
        provider="default",
        issuer="https://sibling-memory.test",
        subject=uuid.uuid4().hex,
        kind="human",
    )
    set_auth_principal(build_internal_proxy_principal(tenant_id=processing_tenant, user_id=user_id))
    try:
        yield processing_tenant
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_background_sibling_dispatched_while_first_runs_does_not_see_its_transcript(
    _background_identity: str,
):
    master = Agent(name="SiblingMemoryMaster")
    research = _GatedResearchSubAgent(name="SiblingResearchAgent")
    master.register_sub_agent(research)

    principal = get_auth_principal()
    assert principal is not None
    conv = await ConversationService.create_conversation(
        title="Background sibling memory", owner_user_id=principal.user_id
    )
    conversation_id = conv.id
    call_a = build_call_id("research_a")
    call_b = build_call_id("research_b")
    task_a_job: asyncio.Task[None] | None = None
    try:
        # Turn one dispatches child A in the background; the worker starts it
        # and it stays running.
        turn_one = ExecutionContext(
            call_id=build_call_id("turn_one"),
            stream=True,
            verbose=True,
            conversation_id=conversation_id,
            message_id="m_turn_one",
            conversation_history=[],
        )
        turn_one.seq_counter = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id)
        await _dispatch_background(master, context=turn_one, tool_name=research.name, call_id=call_a, message=_TASK_A)
        research.gate(_TASK_A)
        task_a_job = asyncio.create_task(_run_background_job(research, conversation_id, call_a))
        await asyncio.wait_for(research.started_event(_TASK_A).wait(), timeout=10)
        await _wait_for_status(conversation_id, call_a, "running")

        # Turn two dispatches same-named child B while A runs. The parent's seq
        # counter is past A's whole block, so only the lifecycle filter keeps
        # A's delegated task out of B's prior memory.
        turn_two = ExecutionContext(
            call_id=build_call_id("turn_two"),
            stream=True,
            verbose=True,
            conversation_id=conversation_id,
            message_id="m_turn_two",
            conversation_history=[_assistant_tool_call(tool_name=research.name, call_id=call_a, message=_TASK_A)],
        )
        turn_two.seq_counter = turn_one.seq_counter
        await _dispatch_background(master, context=turn_two, tool_name=research.name, call_id=call_b, message=_TASK_B)
        payload_b = await _job_payload(conversation_id, call_b)
        assert "BLUEFIN" not in _history_text(payload_b["scoped_history"]), payload_b["scoped_history"]

        await _run_background_job(research, conversation_id, call_b)
        assert _TASK_B in research.received
        assert "BLUEFIN" not in _history_text(research.received[_TASK_B]), research.received[_TASK_B]
        assert await _request_status(conversation_id, call_b) == "completed"

        # A finishes. A blocking call of the same sub-agent now remembers it.
        research.gate(_TASK_A).set()
        await asyncio.wait_for(task_a_job, timeout=10)
        assert await _request_status(conversation_id, call_a) == "completed"

        turn_three = ExecutionContext(
            call_id=build_call_id("turn_three"),
            stream=True,
            verbose=True,
            conversation_id=conversation_id,
            message_id="m_turn_three",
            conversation_history=[
                _assistant_tool_call(tool_name=research.name, call_id=call_a, message=_TASK_A),
                _assistant_tool_call(tool_name=research.name, call_id=call_b, message=_TASK_B),
            ],
        )
        turn_three.seq_counter = turn_two.seq_counter
        follow_up = "Refine the filing summary."
        principal = get_auth_principal()
        assert principal is not None
        async with standalone_conversation_writer(
            conversation_id=conversation_id,
            call_id=turn_three.call_id,
            parent_call_id=turn_three.parent_call_id,
            user_id=principal.user_id,
            message_id=turn_three.message_id,
            agent_id=master._db_agent_id,
        ) as run:
            assert run is not None
            with bind_response_root(turn_three.call_id):
                async for _ in execute_agent_sub_agent(
                    master, research.name, follow_up, turn_three, persist_setup=True
                ):
                    pass
                assert await settle_conversation_run(run_id=run.id, status="completed") is None
        remembered = _history_text(research.received[follow_up])
        assert _TASK_A in remembered and _ANSWER_A in remembered, research.received[follow_up]
        assert _TASK_B in remembered, research.received[follow_up]
    finally:
        if task_a_job is not None and not task_a_job.done():
            research.gate(_TASK_A).set()
            await asyncio.wait_for(task_a_job, timeout=10)
        await drain_background_tasks()
        # The finished children enqueue root follow-ups for this agent-less conversation; they can never apply, and
        # left pending they would be claimed by later tests sharing this session's disposable tenant.
        db = await get_database()
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text(
                    "DELETE FROM persistence_outbox WHERE handler = :handler "
                    "AND payload->>'conversation_id' = :conversation_id"
                ),
                {"handler": HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, "conversation_id": conversation_id},
            )
        await ConversationService.delete_conversation(conversation_id)
