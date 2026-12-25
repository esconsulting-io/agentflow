"""``message_parent`` through real background children and through ``Tool.run``.

The journeys run the child's own ``message_parent`` call from its production
turn loop (the tool must be offered to, and authorized for, a background
child), the parent wake through the outbox, and the parent's answer through
``message_sub_agent``. The error cases call ``Tool.run`` with the runtime a
background child's tool call gets.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from tests.fixtures.process_settings import configure_process_settings
from tests.integration.tools.background_children import (
    SETTLE_TIMEOUT_SECONDS,
    TASK_ID_RE,
    BackgroundChildren,
    ProviderCall,
    ToolUse,
)

pytestmark = [pytest.mark.integration]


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
            "note": "Message sent to the parent.",
        }
    ]
    (message,) = _child_messages(parts, child_call_id)
    assert message.content == "Interim: found two candidate colors."
    assert "message_mode" not in message.extra_metadata
    harness.assert_clean()


async def test_message_parent_errors_and_budget(children) -> None:
    """Fails when message_parent runs outside its own live background task, or when the 13th message is sent.

    Every message wakes the parent, so the child sends its first, twelfth and thirteenth; its saved count is moved on
    past the ones between."""
    gate = asyncio.Event()
    first_sent = asyncio.Event()
    count_moved = asyncio.Event()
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
            if len(results) == 1:
                first_sent.set()
                await asyncio.wait_for(count_moved.wait(), SETTLE_TIMEOUT_SECONDS)
            elif len(results) == 3:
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

        async def messages_counted() -> int:
            return (await harness.job(task_id))["metadata"]["child_message_wakes"]

        gate.set()
        await asyncio.wait_for(first_sent.wait(), SETTLE_TIMEOUT_SECONDS)
        assert await messages_counted() == 1
        await harness.execute(
            "UPDATE batch_jobs SET metadata = jsonb_set(metadata, '{child_message_wakes}', '11') WHERE id = :id",
            {"id": task_id},
        )
        count_moved.set()
        await asyncio.wait_for(budget_observed.wait(), SETTLE_TIMEOUT_SECONDS)
        assert await messages_counted() == 12
        assert [result["sent"] for result in results[:2]] == [True, True]
        over_budget = results[2]
        assert over_budget == {
            "sent": False,
            "task_id": task_id,
            "note": "Message not sent: this task has reached its parent-message budget. Stop messaging the parent, "
            "finish your work, and let it complete.",
        }
        assert [part.content for part in _child_messages(await harness.parts(), child_call_id)] == [
            "update 0",
            "update 1",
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
        count_moved.set()
        finish.set()


async def test_a_stored_send_and_continue_call_still_replays(children) -> None:
    """Fails when a conversation holding a pre-rename message_parent(send_and_continue) call can no longer run."""

    recap_requests: list[ProviderCall] = []

    def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            if "ResearchAgent" in call.last_tool_results():
                return ["summary: the child reported progress"]
            if "SUMMARIZE" in call.last_user_text():
                return [ToolUse("ResearchAgent", {"message": "RECAP: summarize your earlier work.", "blocking": True})]
            return _answer_child(call, answer=None)
        if "RECAP:" in call.last_user_text():
            recap_requests.append(call)
            return ["recap: interim progress was reported"]
        if "message_agent" in call.last_tool_results() or call.follows_own_reply:
            return ["finished"]
        return [ToolUse("message_agent", {"recipient": {"type": "parent"}, "message": "Interim progress."})]

    harness: BackgroundChildren = await children(script)
    await harness.root_turn("START")
    (task_id,) = await harness.background_task_ids("ResearchAgent")
    child_call_id = await harness.call_id_of(task_id)
    await harness.wait_for_status(task_id, {"completed"})
    await harness.wait_for_parent_wake()

    # Rewrite the stored call, its result and its transcript row to the shape
    # conversations recorded before the rename.
    await harness.execute(
        """
        UPDATE conversation_parts
        SET tool_name = 'message_parent',
            input_data = jsonb_set(input_data - 'recipient', '{mode}', '"send_and_continue"')
        WHERE part_type = 'tool_request' AND tool_name = 'message_agent' AND parent_call_id = :scope
        """,
        {"scope": child_call_id},
    )
    await harness.execute(
        """
        UPDATE conversation_parts
        SET tool_name = 'message_parent', output_data = jsonb_build_object(
            'sent', true, 'task_id', CAST(:task_id AS text), 'mode', 'send_and_continue',
            'message_part_id', 'legacy_part', 'message_seq', 1, 'parent_wake_enqueued', true,
            'note', 'Message sent to the parent agent; continuing your work.'
        )
        WHERE part_type = 'tool_response' AND tool_name = 'message_agent' AND parent_call_id = :scope
        """,
        {"scope": child_call_id, "task_id": task_id},
    )
    await harness.execute(
        """
        UPDATE conversation_parts
        SET extra_metadata = jsonb_set(extra_metadata, '{message_mode}', '"send_and_continue"')
        WHERE parent_call_id = :scope AND extra_metadata->>'message_kind' = 'child_agent_message'
        """,
        {"scope": child_call_id},
    )

    await harness.root_turn("SUMMARIZE")
    parts = await harness.parts()
    assert any(part.content == "summary: the child reported progress" for part in parts)
    (recap,) = recap_requests
    replayed_calls = [
        block["input"]
        for message in recap.messages
        if message["role"] == "assistant" and isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "tool_use" and block["name"] == "message_parent"
    ]
    assert replayed_calls == [{"message": "Interim progress.", "mode": "send_and_continue"}]
    stored = next(
        part
        for part in parts
        if part.part_type == "tool_request"
        and part.tool_name == "message_parent"
        and part.parent_call_id == child_call_id
    )
    assert stored.input_data["mode"] == "send_and_continue"
    harness.assert_clean()


async def test_conversation_wake_budget_is_atomic_across_children(children, monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejected publication consumes neither budget and sends no transcript row."""
    configure_process_settings(monkeypatch, CONVERSATION_WAKE_BUDGET="2")
    configure_process_settings(monkeypatch, INTERIM_WAKE_CONCURRENCY="1")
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
