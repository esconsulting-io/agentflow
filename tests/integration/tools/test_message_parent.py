"""``message_parent`` through real background children and through ``Tool.run``.

The journeys run the child's own ``message_parent`` call from its production
turn loop (the tool must be offered to, and authorized for, a background
child), the parent wake through the outbox, and the parent's answer through
``message_sub_agent``. The error cases call ``Tool.run`` with the runtime a
background child's tool call gets.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
from typing import Any

import pytest
import pytest_asyncio

from framework.batch.job_store import sub_agent_async_job_id
from tests.integration.tools.background_children import (
    SETTLE_TIMEOUT_SECONDS,
    TASK_ID_RE,
    BackgroundChildren,
    ProviderCall,
    ToolUse,
    background_children,
)

pytestmark = [pytest.mark.integration, pytest.mark.sub_agents]


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


def _tool_responses(parts: list[Any], tool_name: str, scope_call_id: str) -> list[dict[str, Any]]:
    requests = {
        part.call_id
        for part in parts
        if part.part_type == "tool_request" and part.tool_name == tool_name and part.parent_call_id == scope_call_id
    }
    return [
        part.output_data
        for part in parts
        if part.part_type == "tool_response" and part.call_id in requests and part.status == "completed"
    ]


def _child_messages(parts: list[Any], scope_call_id: str) -> list[Any]:
    return [
        part
        for part in parts
        if part.parent_call_id == scope_call_id and part.extra_metadata.get("message_kind") == "child_agent_message"
    ]


def _answer_child(call: ProviderCall, answer: str | None) -> list[Any]:
    """The root agent's turn: dispatch on START, answer a woken child message, otherwise acknowledge."""
    if call.last_tool_results():
        return ["noted"]
    prompt = call.last_user_text()
    if "START" in prompt:
        return [ToolUse("ResearchAgent", {"message": "Ask the parent which color to use.", "blocking": False})]
    if "<sub_agent_message" in prompt and answer is not None:
        task_id = TASK_ID_RE.search(prompt)
        assert task_id is not None, prompt
        return [
            ToolUse("message_agent", {"recipient": {"type": "task", "task_id": task_id.group(1)}, "message": answer})
        ]
    return ["noted"]


async def test_a_background_child_sends_and_the_parent_is_woken(children) -> None:
    """Fails when a background child cannot call message_parent, when send is mis-shaped, or when no wake runs."""

    def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            return _answer_child(call, answer=None)
        assert "message_agent" in call.tool_names
        results = call.last_tool_results()
        if "message_agent" in results:
            return ["finished"]
        if call.follows_own_reply:
            return ["finished"]
        return [
            ToolUse(
                "message_agent", {"recipient": {"type": "parent"}, "message": "Interim: found two candidate colors."}
            )
        ]

    harness: BackgroundChildren = await children(script)
    await harness.root_turn("START")
    (task_id,) = await harness.background_task_ids("ResearchAgent")
    child_call_id = await harness.call_id_of(task_id)
    await harness.wait_for_status(task_id, {"completed"})
    await harness.wait_for(
        lambda _parts: any(
            call.agent == "MainAgent" and "Interim: found two candidate colors." in call.last_user_text()
            for call in harness.provider.calls
        ),
        "the parent wake turn",
    )

    parts = await harness.parts()
    assert _tool_responses(parts, "message_agent", child_call_id) == [
        {
            "sent": True,
            "task_id": task_id,
            "note": "Message sent to the parent. Continue your work, or end this turn if you need its answer.",
        }
    ]
    (message,) = _child_messages(parts, child_call_id)
    assert message.content == "Interim: found two candidate colors."
    assert "message_mode" not in message.extra_metadata
    harness.assert_clean()


async def test_message_parent_errors_and_budget(children) -> None:
    """Fails when message_parent runs outside its own live background task, or when the 13th message is sent."""
    gate = asyncio.Event()
    finish = asyncio.Event()
    budget_observed = asyncio.Event()
    results: list[dict[str, Any]] = []

    async def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            return _answer_child(call, answer=None)
        if call.follows_own_reply:
            return ["finished"]
        tool_results = call.last_tool_results()
        if "message_agent" in tool_results:
            results.append(json.loads(tool_results["message_agent"]))
            if len(results) == 13:
                budget_observed.set()
                await asyncio.wait_for(finish.wait(), SETTLE_TIMEOUT_SECONDS)
                return ["finished"]
        else:
            await asyncio.wait_for(gate.wait(), SETTLE_TIMEOUT_SECONDS)
        return [ToolUse("message_agent", {"recipient": {"type": "parent"}, "message": f"update {len(results)}"})]

    try:
        harness: BackgroundChildren = await children(script)
        await harness.root_turn("START")
        (task_id,) = await harness.background_task_ids("ResearchAgent")
        child_call_id = await harness.call_id_of(task_id)
        await harness.wait_for_status(task_id, {"processing"})

        async def scope_parts() -> int:
            return len([part for part in await harness.parts() if part.parent_call_id == child_call_id])

        scope_before = await scope_parts()

        not_background = (
            await harness.run_tool(
                "message_agent",
                {"recipient": {"type": "parent"}, "message": "hi"},
                harness.runtime(agent="ResearchAgent"),
            )
        ).failed("NOT_BACKGROUND_SUB_AGENT")
        assert not_background["error_message"] == (
            "Messaging a parent requires a background sub-agent. You are running blocking or as the root agent: "
            "put this in your final answer instead."
        )
        mismatched = harness.runtime(
            agent="ResearchAgent", parent_call_id="call_someone_else", background_task_id=task_id
        )
        (
            await harness.run_tool("message_agent", {"recipient": {"type": "parent"}, "message": "hi"}, mismatched)
        ).failed("NOT_BACKGROUND_SUB_AGENT")
        unknown = (
            await harness.run_tool(
                "message_agent",
                {"recipient": {"type": "parent"}, "message": "hi"},
                harness.child_runtime("call_without_a_job"),
            )
        ).failed("TASK_NOT_FOUND")
        unknown_task_id = sub_agent_async_job_id(harness.conversation_id, "call_without_a_job")
        assert unknown["error_message"] == (
            f"Your background task record was not found: {unknown_task_id!r}. Nothing was sent; put anything "
            "the parent needs in your final answer."
        )
        other_user = harness.runtime(
            agent="ResearchAgent",
            user_id="afp:v1:other-user",
            parent_call_id=child_call_id,
            background_task_id=task_id,
        )
        (
            await harness.run_tool("message_agent", {"recipient": {"type": "parent"}, "message": "hi"}, other_user)
        ).failed("TASK_NOT_FOUND")
        no_conversation = harness.runtime(
            agent="ResearchAgent", conversation_id=None, parent_call_id=child_call_id, background_task_id=task_id
        )
        # The own-task id is derived from the conversation, so without one the run cannot be verified as background.
        (
            await harness.run_tool("message_agent", {"recipient": {"type": "parent"}, "message": "hi"}, no_conversation)
        ).failed("NOT_BACKGROUND_SUB_AGENT")
        renamed_mode = await harness.run_tool(
            "message_agent",
            {"recipient": {"type": "parent"}, "message": "hi", "mode": "send_and_continue"},
            harness.child_runtime(child_call_id),
        )
        assert renamed_mode.error is not None and renamed_mode.error["error_type"] == "ToolValidationError"
        assert "mode" in renamed_mode.error["error_message"]
        assert await scope_parts() == scope_before

        gate.set()
        await asyncio.wait_for(budget_observed.wait(), SETTLE_TIMEOUT_SECONDS)
        assert len(results) == 13
        assert [result["sent"] for result in results[:12]] == [True] * 12
        over_budget = results[12]
        assert over_budget == {
            "sent": False,
            "task_id": task_id,
            "note": "Message not sent: this task has reached its parent-message budget. Stop messaging the parent, "
            "finish your work, and let it complete.",
        }
        assert [part.content for part in _child_messages(await harness.parts(), child_call_id)] == [
            f"update {index}" for index in range(12)
        ]

        finish.set()
        await harness.wait_for_status(task_id, {"completed"})
        scope_after_completion = await scope_parts()
        finished = (
            await harness.run_tool(
                "message_agent",
                {"recipient": {"type": "parent"}, "message": "late"},
                harness.child_runtime(child_call_id),
            )
        ).failed("TASK_NOT_RUNNING")
        assert finished["error_message"] == (
            "This task is already completed; the parent was not messaged. Put anything the parent needs in your final "
            "answer."
        )
        assert await scope_parts() == scope_after_completion
        harness.assert_clean()
    finally:
        gate.set()
        finish.set()


async def test_conversation_wake_budget_is_atomic_across_children(children, monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejected publication consumes neither budget and sends no transcript row."""
    monkeypatch.setenv("CONVERSATION_WAKE_BUDGET", "2")
    monkeypatch.setenv("INTERIM_WAKE_CONCURRENCY", "1")
    children_gate = asyncio.Event()
    first_wake_gate = asyncio.Event()
    wakes_started: list[str] = []
    second_a = asyncio.Event()
    start_b = asyncio.Event()
    b_observed = asyncio.Event()
    a_budget_observed = asyncio.Event()
    replies: dict[str, list[dict[str, Any]]] = {"A": [], "B": []}

    async def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            prompt = call.last_user_text()
            if "START" in prompt and not call.last_tool_results():
                return [
                    ToolUse("ResearchAgent", {"message": "Child A works.", "blocking": False}),
                    ToolUse("ResearchAgent", {"message": "Child B works.", "blocking": False}),
                ]
            if "<sub_agent_message" in prompt and not call.last_tool_results():
                wakes_started.append(prompt)
                if len(wakes_started) == 1:
                    await asyncio.wait_for(first_wake_gate.wait(), SETTLE_TIMEOUT_SECONDS)
            return ["noted"]
        if call.follows_own_reply:
            return ["finished"]
        if "Child A works." in call.all_text():
            label = "A"
        else:
            assert "Child B works." in call.all_text()
            label = "B"
        results = call.last_tool_results()
        if "message_agent" in results:
            replies[label].append(json.loads(results["message_agent"]))
            if label == "B":
                b_observed.set()
            elif len(replies["A"]) == 1:
                await asyncio.wait_for(second_a.wait(), SETTLE_TIMEOUT_SECONDS)
                return [ToolUse("message_agent", {"recipient": {"type": "parent"}, "message": "A: second"})]
            else:
                a_budget_observed.set()
            await asyncio.wait_for(children_gate.wait(), SETTLE_TIMEOUT_SECONDS)
            return ["finished"]
        if label == "A":
            return [ToolUse("message_agent", {"recipient": {"type": "parent"}, "message": "A: first"})]
        await asyncio.wait_for(start_b.wait(), SETTLE_TIMEOUT_SECONDS)
        return [
            ToolUse(
                "message_agent",
                {
                    "recipient": {"type": "parent"},
                    "message": "B: which source?",
                },
            )
        ]

    try:
        harness: BackgroundChildren = await children(script)
        await harness.root_turn("START")
        task_a = await harness.background_task_id("ResearchAgent", "Child A works.")
        task_b = await harness.background_task_id("ResearchAgent", "Child B works.")
        await harness.wait_for_status(task_a, {"processing"})
        await harness.wait_for_status(task_b, {"processing"})
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_TIMEOUT_SECONDS
        while not wakes_started:
            assert loop.time() < deadline, "the first parent wake never started"
            await asyncio.sleep(0.1)

        start_b.set()
        await asyncio.wait_for(b_observed.wait(), SETTLE_TIMEOUT_SECONDS)
        assert len(replies["A"]) == 1 and replies["A"][0]["sent"] is True
        assert len(replies["B"]) == 1
        assert replies["B"][0]["sent"] is True
        assert replies["B"][0]["task_id"] == task_b

        second_a.set()
        await asyncio.wait_for(a_budget_observed.wait(), SETTLE_TIMEOUT_SECONDS)
        assert len(replies["A"]) == 2
        over_conversation_budget = replies["A"][1]
        assert over_conversation_budget == {
            "sent": False,
            "task_id": task_a,
            "note": "Message not sent: this conversation has reached its aggregate parent-message budget across all "
            "sub-agents. Stop messaging the parent, finish your work, and let it complete.",
        }
        job_a = await harness.job(task_a)
        metadata_a = json.loads(job_a["metadata"]) if isinstance(job_a["metadata"], str) else job_a["metadata"]
        assert metadata_a["child_message_wakes"] == 1

        first_wake_gate.set()
        children_gate.set()
        await harness.wait_for_status(task_a, {"completed"})
        await harness.wait_for_status(task_b, {"completed"})
        harness.assert_clean()
    finally:
        first_wake_gate.set()
        children_gate.set()
        second_a.set()
        start_b.set()
