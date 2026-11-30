"""``message_sub_agent`` through ``Tool.run`` against real background children.

A real ``ResearchAgent`` child runs on the in-process worker
(``background_children``). The child holds its first model call on a gate, so
the parent's message always arrives while the task is running, and the child
reads it at its next turn boundary.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
import pytest_asyncio

from tests.integration.tools.background_children import (
    SETTLE_TIMEOUT_SECONDS,
    BackgroundChildren,
    ProviderCall,
    ProviderError,
    ToolUse,
    background_children,
)

pytestmark = [pytest.mark.integration]

_SEND_NOTE = "Message saved; the agent reads it at its next turn boundary."


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


class HeldChild:
    """A ResearchAgent child that waits on ``first_call`` and answers 'use red' with 'done: red'."""

    def __init__(self, *, fail_after_message: bool = False, heads_up: bool = False) -> None:
        self.first_call = asyncio.Event()
        self.continuation = asyncio.Event()
        self.continuation.set()
        self.fail_after_message = fail_after_message
        self.heads_up = heads_up

    async def __call__(self, call: ProviderCall) -> Any:
        if call.agent == "MainAgent":
            if "START" in call.last_user_text() and not call.last_tool_results():
                return [ToolUse("ResearchAgent", {"message": "Research the color question.", "blocking": False})]
            return ["noted"]
        text = call.all_text()
        if call.follows_own_reply or "done: red" in text:
            await asyncio.wait_for(self.continuation.wait(), SETTLE_TIMEOUT_SECONDS)
            return ["finished"]
        if "use red" in text and "done: red" not in text:
            if self.fail_after_message:
                return ProviderError("scripted provider rejection")
            if self.heads_up and "message_agent" not in call.last_tool_results():
                return [
                    ToolUse(
                        "message_agent", {"recipient": {"type": "parent"}, "message": "Heads up: checking the palette."}
                    )
                ]
            return ["done: red"]
        if not call.last_tool_results():
            await asyncio.wait_for(self.first_call.wait(), SETTLE_TIMEOUT_SECONDS)
            return [ToolUse("get_current_conversation_link", {"label": "orchestration"})]
        return ["finished"]


async def _dispatch(start: Callable[..., Any], child: Callable[[ProviderCall], Any]) -> tuple[BackgroundChildren, str]:
    harness: BackgroundChildren = await start(child)
    await harness.root_turn("START")
    (task_id,) = await harness.background_task_ids("ResearchAgent")
    await harness.wait_for_status(task_id, {"processing"})
    return harness, task_id


def _parent_messages(parts: list[Any], scope_call_id: str) -> list[str]:
    return [
        part.content
        for part in parts
        if part.part_type == "user"
        and part.parent_call_id == scope_call_id
        and part.extra_metadata.get("message_kind") == "parent_agent_message"
    ]


async def test_send_delivers_at_the_next_turn_boundary_and_rejects_every_other_caller(children) -> None:
    """Fails when send is mis-shaped, when a foreign caller can see or write the task, or when a finished task
    accepts a foreign caller."""
    child = HeldChild()
    try:
        harness, task_id = await _dispatch(children, child)
        scope_call_id = await harness.call_id_of(task_id)

        async with harness.parent_turn() as runtime:
            sent = await harness.run_tool(
                "message_agent", {"recipient": {"type": "task", "task_id": task_id}, "message": "use red"}, runtime
            )
        assert sent.ok() == {"sent": True, "task_id": task_id, "status": "running", "note": _SEND_NOTE}
        assert _parent_messages(await harness.parts(), scope_call_id) == ["use red"]
        (saved,) = [
            part for part in await harness.parts() if part.parent_call_id == scope_call_id and part.content == "use red"
        ]
        assert saved.extra_metadata == {
            "message_kind": "parent_agent_message",
            "source": "parent_agent",
            "source_agent_name": "MainAgent",
        }

        parts_before = len(await harness.parts())
        by_label = (
            await harness.run_tool(
                "message_agent",
                {"recipient": {"type": "task", "task_id": "ResearchAgent"}, "message": "x"},
                harness.runtime(),
            )
        ).failed("TASK_NOT_FOUND")
        assert by_label["error_info"]["details"] == {
            "requested_task_id": "ResearchAgent",
            "available_tasks": [{"task_id": task_id, "tool_name": "ResearchAgent"}],
            "available_tasks_total": 1,
            "available_tasks_truncated": False,
        }
        assert task_id in by_label["error_message"]
        deferred = [await harness.queue_deferred_child() for _ in range(6)]
        truncated_error = (
            await harness.run_tool(
                "message_agent",
                {"recipient": {"type": "task", "task_id": "ResearchAgent"}, "message": "x"},
                harness.runtime(),
            )
        ).failed("TASK_NOT_FOUND")
        truncated = truncated_error["error_info"]["details"]
        assert truncated["available_tasks_total"] == 7
        assert truncated["available_tasks_truncated"] is True
        assert len(truncated["available_tasks"]) == 5
        assert {entry["task_id"] for entry in truncated["available_tasks"]} <= {task_id, *deferred}
        assert "Your runnable tasks in this conversation (showing 5 of 7): " in truncated_error["error_message"]

        other_conversation = await harness.new_conversation()
        foreign_runtimes = {
            "other user": harness.runtime(user_id="afp:v1:other-user"),
            "other agent": harness.runtime(agent="ResearchAgent"),
            "other conversation": harness.runtime(conversation_id=other_conversation),
        }
        before_foreign_messages = _parent_messages(await harness.parts(), scope_call_id)
        for caller, runtime in foreign_runtimes.items():
            error = (
                await harness.run_tool(
                    "message_agent", {"recipient": {"type": "task", "task_id": task_id}, "message": "leak"}, runtime
                )
            ).failed("TASK_NOT_FOUND")
            assert error["error_info"]["details"]["available_tasks"] == [], caller
            assert error["error_message"].startswith(f"Background task not found: '{task_id}'."), caller
            assert _parent_messages(await harness.parts(), scope_call_id) == before_foreign_messages, caller

        missing = (
            await harness.run_tool(
                "message_agent",
                {"recipient": {"type": "task", "task_id": task_id}, "message": "x"},
                harness.runtime(conversation_id=None),
            )
        ).failed("MISSING_CONTEXT")
        assert missing["error_message"] == "message_agent requires an authenticated user, agent and conversation."

        for rejected_fields in (
            {"message": "   "},
            {"mode": "send_and_wait", "timeout_seconds": 3},
            {"continue_after_reply": True},
        ):
            arguments = {
                "recipient": {"type": "task", "task_id": task_id},
                "message": "x",
                **rejected_fields,
            }
            outcome = await harness.run_tool("message_agent", arguments, harness.runtime())
            assert outcome.error is not None and outcome.error["error_type"] == "ToolValidationError", arguments
        assert len(await harness.parts()) == parts_before

        child.first_call.set()
        await harness.wait_for_status(task_id, {"completed"})
        parts = await harness.parts()
        answers = [
            part.content for part in parts if part.parent_call_id == scope_call_id and part.content == "done: red"
        ]
        assert answers == ["done: red"]

        harness.assert_clean()
    finally:
        child.first_call.set()
        child.continuation.set()


async def test_a_failed_child_delivers_one_failed_notice_with_its_error(children) -> None:
    """A failed child is reported as failed, with its task identity and provider error."""
    child = HeldChild(fail_after_message=True)

    async def script(call: ProviderCall):
        if call.agent == "MainAgent" and "- status: failed" in call.all_text():
            import sqlalchemy as sa

            from framework.database.connection import get_async_session

            async with get_async_session() as session:
                cleanup_id = await session.scalar(
                    sa.text(
                        "SELECT id FROM batch_jobs WHERE metadata->>'operation'='subtree_cancellation' "
                        "AND metadata->'config'->>'conversation_id'=:cid "
                        "AND metadata->'config'->>'parent_call_id'=:call"
                    ),
                    {"cid": harness.conversation_id, "call": await harness.call_id_of(task_id)},
                )
            # Failure cleanup must not cancel the parent's in-flight error delivery.
            assert isinstance(cleanup_id, str)
            await harness.wait_for_status(cleanup_id, {"completed"})
        return await child(call)

    try:
        harness, task_id = await _dispatch(children, script)

        async with harness.parent_turn() as runtime:
            outcome = (
                await harness.run_tool(
                    "message_agent",
                    {"recipient": {"type": "task", "task_id": task_id}, "message": "use red"},
                    runtime,
                )
            ).ok()
        assert outcome == {"sent": True, "task_id": task_id, "status": "running", "note": _SEND_NOTE}
        child.first_call.set()
        await harness.wait_for_status(task_id, {"failed"})
        await harness.wait_for(
            lambda parts: any(part.extra_metadata.get("task_id") == task_id for part in parts),
            "the parent's failure notice",
        )
        notice = next(part for part in await harness.parts() if part.extra_metadata.get("task_id") == task_id)
        assert notice.extra_metadata["trigger_display"] == "Research failed"
        assert "- status: failed" in notice.content
        await harness.wait_for(
            lambda _parts: any(
                call.agent == "MainAgent"
                and task_id in call.all_text()
                and "- status: failed" in call.all_text()
                and "Anthropic rejected the request with HTTP 400" in call.all_text()
                for call in harness.provider.calls
            ),
            "the parent to receive the failure and its error",
        )
        child.fail_after_message = False
        async with harness.parent_turn() as runtime:
            resumed = (
                await harness.run_tool(
                    "message_agent",
                    {"recipient": {"type": "task", "task_id": task_id}, "message": "use red"},
                    runtime,
                )
            ).ok()
        assert resumed["task_id"] == task_id and resumed["status"] == "queued"
        await harness.wait_for(
            lambda parts: any(
                p.part_type == "sub_agent_response" and p.output_data.get("result") == "done: red" for p in parts
            ),
            "the same writer to recover from explicit new input",
        )
        harness.assert_clean()
    finally:
        child.first_call.set()
        child.continuation.set()
