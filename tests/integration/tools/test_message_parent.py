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
            "mode": "send",
            "note": "Message sent to the parent agent; continue your work.",
        }
    ]
    (message,) = _child_messages(parts, child_call_id)
    assert message.content == "Interim: found two candidate colors."
    assert message.extra_metadata["message_mode"] == "send"
    harness.assert_clean()


async def test_send_and_wait_receives_the_parent_reply_exactly_once(children) -> None:
    """Fails when the reply is missed, re-injected at the next turn boundary, ordered before the question, or
    the result the model reads carries the consumed row's internal seq, or the parent's wake does not tell it
    how to answer a sub-agent that requested a reply."""
    model_visible_results: list[dict[str, Any]] = []
    wake_prompts: list[str] = []

    def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            if "<sub_agent_message" in call.last_user_text() and not call.last_tool_results():
                wake_prompts.append(call.last_user_text())
            return _answer_child(call, answer="blue")
        results = call.last_tool_results()
        if "message_agent" in results:
            model_visible_results.append(json.loads(results["message_agent"]))
            reply = model_visible_results[-1]["reply"]
            return [f"done: {reply['content']}"]
        if call.follows_own_reply:
            return ["finished"]
        return [
            ToolUse(
                "message_agent",
                {
                    "recipient": {"type": "parent"},
                    "message": "Which color should I use?",
                    "mode": "send_and_wait",
                    "timeout_seconds": 90,
                },
            )
        ]

    harness: BackgroundChildren = await children(script)
    await harness.root_turn("START")
    (task_id,) = await harness.background_task_ids("ResearchAgent")
    child_call_id = await harness.call_id_of(task_id)
    await harness.wait_for_status(task_id, {"completed"})

    parts = await harness.parts()
    (reply_part,) = [
        part
        for part in parts
        if part.parent_call_id == child_call_id and part.extra_metadata.get("message_kind") == "parent_agent_message"
    ]
    assert reply_part.content == "blue"
    assert reply_part.extra_metadata["reply_consumed_inline"] is True
    expected_result = {
        "sent": True,
        "task_id": task_id,
        "mode": "send_and_wait",
        "reply_ready": True,
        "reply": {"content": "blue"},
        "note": "The parent replied.",
    }
    assert _tool_responses(parts, "message_agent", child_call_id) == [expected_result]
    assert model_visible_results == [expected_result]
    (wake_prompt,) = wake_prompts
    assert (
        f"The sub-agent requested a reply when it sent this message. Call "
        f"message_agent(recipient={{'type': 'task', 'task_id': {task_id!r}}}, "
        "message=...) with your answer or decision if the task still accepts messages. If it has already finished, "
        "treat this as a delayed notification instead of claiming it remains blocked."
    ) in wake_prompt
    answer = next(part for part in parts if part.parent_call_id == child_call_id and part.content == "done: blue")
    assert answer.seq > reply_part.seq
    child_requests_after_reply = [
        call
        for call in harness.provider.calls
        if call.agent == "ResearchAgent" and "message_agent" in call.last_tool_results()
    ]
    assert len(child_requests_after_reply) == 1
    injected_user_turns = [
        message
        for call in harness.provider.calls
        if call.agent == "ResearchAgent"
        for message in call.messages
        if message["role"] == "user" and isinstance(message["content"], str) and message["content"] == "blue"
    ]
    assert injected_user_turns == []
    harness.assert_clean()


async def test_a_parent_that_runs_without_replying_reads_as_parent_ran_no_reply(children) -> None:
    """Fails when a parent that ran but chose not to answer is indistinguishable from a wake that never ran."""

    def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            return _answer_child(call, answer=None)
        results = call.last_tool_results()
        if "message_agent" in results:
            return ["proceeding on an assumption"]
        if call.follows_own_reply:
            return ["finished"]
        return [
            ToolUse(
                "message_agent",
                {
                    "recipient": {"type": "parent"},
                    "message": "Need a color?",
                    "mode": "send_and_wait",
                    "timeout_seconds": 8,
                },
            )
        ]

    harness: BackgroundChildren = await children(script)
    await harness.root_turn("START")
    (task_id,) = await harness.background_task_ids("ResearchAgent")
    child_call_id = await harness.call_id_of(task_id)
    await harness.wait_for_status(task_id, {"completed"})

    (result,) = _tool_responses(await harness.parts(), "message_agent", child_call_id)
    assert result == {
        "sent": True,
        "task_id": task_id,
        "mode": "send_and_wait",
        "reply_ready": False,
        "reply": None,
        "no_reply_reason": "parent_ran_no_reply",
        "note": "The parent agent ran but did not reply before the wait timed out. Do NOT keep waiting: proceed with "
        "an explicit stated assumption (say what you are assuming) and continue your work; the parent may still "
        "reply on its next turn and you can adjust then.",
    }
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
        assert "'send'" in renamed_mode.error["error_message"]
        assert await scope_parts() == scope_before

        gate.set()
        await asyncio.wait_for(budget_observed.wait(), SETTLE_TIMEOUT_SECONDS)
        assert len(results) == 13
        assert [result["sent"] for result in results[:12]] == [True] * 12
        over_budget = results[12]
        assert over_budget == {
            "sent": False,
            "task_id": task_id,
            "mode": "send",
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


async def test_the_conversation_budget_and_an_unobserved_wake(children, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the conversation-wide wake budget lets a third message through, when a rejected message burns
    the child's own budget, or when a wake that never ran reads as a parent that chose not to reply."""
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
                    "mode": "send_and_wait",
                    "timeout_seconds": 3,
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
        unobserved = replies["B"][0]
        assert unobserved == {
            "sent": True,
            "task_id": task_b,
            "mode": "send_and_wait",
            "reply_ready": False,
            "reply": None,
            "no_reply_reason": "wake_not_observed",
            "note": "No parent turn was observed before the wait timed out (it may not have run yet). Do NOT keep "
            "waiting: proceed with an explicit stated assumption (say what you are assuming) and continue your work; "
            "the parent may still reply on its next turn and you can adjust then.",
        }

        second_a.set()
        await asyncio.wait_for(a_budget_observed.wait(), SETTLE_TIMEOUT_SECONDS)
        assert len(replies["A"]) == 2
        over_conversation_budget = replies["A"][1]
        assert over_conversation_budget == {
            "sent": False,
            "task_id": task_a,
            "mode": "send",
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
