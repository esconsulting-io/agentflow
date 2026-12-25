"""Parent wakes and completion follow-ups of real background children.

The child-to-parent wake and the completion follow-up both reach the root agent
through the outbox. These tests pin what makes them durable and independent: a
failed wake is requeued as a wake job and its retry delivers it, one chat's queued
wakes hold one interim permit, a completion follow-up is not throttled by the
interim-wake cap, a follow-up that cannot be enqueued leaves the job unfinished
rather than finished with no follow-up. Non-contract terminal payload finalization
is covered with actual claimed producer settlement in test_outbox_service.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import dataclasses
from typing import Any

import pytest

from agentflow_core.agents.child_message_wake_jobs import CHILD_MESSAGE_WAKE_OPERATION
from agentflow_core.batch import internal_wake_jobs, wake_throttle
from agentflow_core.batch.background_follow_up import background_follow_up_seed_part_id
from agentflow_core.cancellation import wait_for_call_inactive
from agentflow_core.database.outbox_contract import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from agentflow_core.execution_contract import build_execution_part_id
from tests.fixtures.process_settings import configure_process_settings
from tests.integration.tools.background_children import (
    SETTLE_TIMEOUT_SECONDS,
    BackgroundChildren,
    ProviderCall,
    ProviderError,
    ToolUse,
)

pytestmark = [pytest.mark.integration]

_COMPLETION = "A non-blocking sub-agent call you initiated has finished."


async def test_parent_consuming_a_result_before_delivery_does_not_get_a_late_acknowledgement(
    children, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Result publication and its ordinary input receipt must be one transaction.

    A delayed delivery worker must not invent new input after a foreground
    turn has already read the result and answered the user.
    """
    from agentflow_core.agents import background_delivery
    from agentflow_core.batch import background_follow_up_jobs

    child_finish = asyncio.Event()
    delivery_started = asyncio.Event()
    release_delivery = asyncio.Event()
    route_to_manager = background_delivery.deliver_to_delegated_manager

    async def delayed_delivery(*args, **kwargs):
        # The root has no delegating manager, so delivery next persists the completion receipt.
        delivered = await route_to_manager(*args, **kwargs)
        delivery_started.set()
        await release_delivery.wait()
        return delivered

    monkeypatch.setattr(background_delivery, "deliver_to_delegated_manager", delayed_delivery)

    async def script(call: ProviderCall) -> list[Any]:
        if call.agent != "MainAgent":
            await child_finish.wait()
            return ["CHILD_VERSE: let the brass keys rest."]
        if "START" in call.last_user_text() and not call.last_tool_results():
            return [ToolUse("ResearchAgent", {"message": "Write a stanza.", "blocking": False})]
        if "STATUS" in call.last_user_text():
            assert "CHILD_VERSE" in str(call.messages)
            return ["Combined poem: let the brass keys rest."]
        return ["waiting"]

    harness: BackgroundChildren = await children(script)
    try:
        await harness.root_turn("START")
        (task_id,) = await harness.background_task_ids("ResearchAgent")
        child_finish.set()
        await asyncio.wait_for(delivery_started.wait(), timeout=SETTLE_TIMEOUT_SECONDS)
        assert (await harness.job(task_id))["status"] == "completed"
        await harness.root_turn("STATUS")
        root_calls = sum(call.agent == "MainAgent" for call in harness.provider.calls)
        release_delivery.set()
        follow_up_id = background_follow_up_jobs.background_follow_up_job_id(task_id)
        await harness.wait_for_status(follow_up_id, {"completed"})
        assert sum(call.agent == "MainAgent" for call in harness.provider.calls) == root_calls
        harness.assert_clean()
    finally:
        child_finish.set()
        release_delivery.set()


def _is_wake(call: ProviderCall) -> bool:
    return call.agent == "MainAgent" and "<sub_agent_message" in call.last_user_text() and not call.last_tool_results()


async def _until(condition: Callable[[], Any], what: str, harness: BackgroundChildren) -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SETTLE_TIMEOUT_SECONDS
    while True:
        value = condition()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        harness.assert_clean()
        assert loop.time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.25)


def _wake_calls(harness: BackgroundChildren) -> int:
    return sum(1 for call in harness.provider.calls if _is_wake(call))


async def _wake_job(harness: BackgroundChildren) -> dict[str, Any] | None:
    result = await harness.execute(
        "SELECT status, failed_attempts, error FROM batch_jobs WHERE metadata->>'operation' = :operation",
        {"operation": CHILD_MESSAGE_WAKE_OPERATION},
    )
    rows = [dict(row) for row in result.mappings()]
    assert len(rows) <= 1, rows
    return rows[0] if rows else None


async def _outbox_rows(harness: BackgroundChildren, handler: str) -> list[dict[str, Any]]:
    result = await harness.execute(
        "SELECT attempts, last_error FROM persistence_outbox WHERE handler = :handler", {"handler": handler}
    )
    return [dict(row) for row in result.mappings()]


async def test_a_failed_parent_wake_is_requeued_and_its_retry_delivers_it(
    children, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a wake whose parent turn failed is dropped or marked done instead of requeued with its error,
    or when its message never reaches a later root turn."""
    # A retry that starts replaces the saved error, so none is due until the error has been read.
    monkeypatch.setattr(internal_wake_jobs, "INTERNAL_WAKE_RETRY_BACKOFF_SECONDS", 3600)
    retry_gate = asyncio.Event()

    async def script(call: ProviderCall) -> Any:
        if call.agent == "MainAgent":
            if "START" in call.last_user_text() and not call.last_tool_results():
                return [ToolUse("ResearchAgent", {"message": "Report in.", "blocking": False})]
            if _is_wake(call):
                if _wake_calls(harness) == 1:
                    return ProviderError("parent model failed")
                await retry_gate.wait()
            return ["noted"]
        if call.last_tool_results() or call.follows_own_reply:
            return ["finished"]
        return [ToolUse("message_agent", {"recipient": {"type": "parent"}, "message": "Interim finding."})]

    harness: BackgroundChildren = await children(script)
    try:
        await harness.root_turn("START")
        (task_id,) = await harness.background_task_ids("ResearchAgent")
        await harness.wait_for_status(task_id, {"completed"})

        async def requeued() -> dict[str, Any] | None:
            job = await _wake_job(harness)
            return job if job is not None and job["failed_attempts"] == 1 else None

        job = await _until(requeued, "the failed wake to be requeued", harness)
        assert job["status"] in {"queued", "processing"}
        assert job["error"] == (
            "Parent wake follow-up failed: ProviderRequestError: Anthropic rejected the request with HTTP 400"
        )
        await harness.execute(
            "UPDATE batch_jobs SET run_after = now() WHERE metadata->>'operation' = :operation",
            {"operation": CHILD_MESSAGE_WAKE_OPERATION},
        )
    finally:
        retry_gate.set()

    async def delivered() -> bool:
        job = await _wake_job(harness)
        return job is not None and job["status"] == "completed"

    await _until(delivered, "the retried wake to complete", harness)
    # The message reaches a later root turn: the retried wake, or a successful root turn whose input
    # already held its unconsumed receipt (which consumes it, so the retry then finishes without a call).
    assert (
        sum(1 for call in harness.provider.calls if call.agent == "MainAgent" and "Interim finding." in call.all_text())
        >= 2
    )
    harness.assert_clean()


async def test_a_completion_follow_up_runs_while_the_interim_wake_cap_is_full(
    children, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a sub-agent's completion follow-up waits on the interim-wake cap that a held parent wake in
    another conversation fills."""
    configure_process_settings(monkeypatch, INTERIM_WAKE_CONCURRENCY="1")
    wake_gate = asyncio.Event()

    async def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            prompt = call.last_user_text()
            if call.last_tool_results():
                return ["noted"]
            if "START-X" in prompt:
                return [ToolUse("ResearchAgent", {"message": "Child X reports.", "blocking": False})]
            if "START-Y" in prompt:
                return [ToolUse("ResearchAgent", {"message": "Child Y finishes.", "blocking": False})]
            if _is_wake(call):
                await wake_gate.wait()
            return ["noted"]
        if call.last_tool_results() or call.follows_own_reply:
            return ["finished"]
        if "Child X reports." in call.all_text():
            return [ToolUse("message_agent", {"recipient": {"type": "parent"}, "message": "X interim."})]
        return ["finished"]

    harness: BackgroundChildren = await children(script)
    try:
        await harness.root_turn("START-X")
        await _until(lambda: any(_is_wake(call) for call in harness.provider.calls), "the held wake", harness)
        assert wake_throttle.interim_wake_slot().locked()

        other = dataclasses.replace(harness, conversation_id=await harness.new_conversation())
        await other.root_turn("START-Y")
        (task_y,) = await other.background_task_ids("ResearchAgent")
        await _until(
            lambda: any(
                call.agent == "MainAgent"
                and _COMPLETION in call.last_user_text()
                and f"task_id: {task_y}" in call.last_user_text()
                for call in harness.provider.calls
            ),
            "Y's completion follow-up",
            harness,
        )
        assert wake_throttle.interim_wake_slot().locked()
    finally:
        wake_gate.set()
    harness.assert_clean()


async def test_queued_wakes_of_one_chat_hold_one_interim_permit(children, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a chat's second queued parent wake takes a global interim permit while its first wake still
    owns the conversation, starving another conversation's wake."""
    configure_process_settings(monkeypatch, INTERIM_WAKE_CONCURRENCY="2")
    wake_gate = asyncio.Event()
    first_wake_started = asyncio.Event()

    async def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            prompt = call.last_user_text()
            if call.last_tool_results():
                return ["noted"]
            if "START-X" in prompt:
                return [ToolUse("ResearchAgent", {"message": "Child X reports twice.", "blocking": False})]
            if "START-Y" in prompt:
                return [ToolUse("ResearchAgent", {"message": "Child Y reports.", "blocking": False})]
            if _is_wake(call) and "X first." in prompt:
                first_wake_started.set()
                await wake_gate.wait()
            return ["noted"]
        text = call.all_text()
        if "Child X reports twice." in text:
            # The child's own messages are tool inputs, which its later requests carry only as tool_use blocks.
            sent = list(call._tool_names_by_id().values()).count("message_agent")
            if sent >= 2:
                return ["finished"]
            if sent:
                # A later saved message may join the active wake's input. Publish it
                # only after the first request is held, so this case tests queued permits.
                await first_wake_started.wait()
            return [
                ToolUse(
                    "message_agent", {"recipient": {"type": "parent"}, "message": "X second." if sent else "X first."}
                )
            ]
        if "Child Y reports." in text and not call.last_tool_results():
            return [ToolUse("message_agent", {"recipient": {"type": "parent"}, "message": "Y only."})]
        return ["finished"]

    harness: BackgroundChildren = await children(script)
    try:
        await harness.root_turn("START-X")
        await _until(
            lambda: any(_is_wake(call) and "X first." in call.last_user_text() for call in harness.provider.calls),
            "X's held first wake",
            harness,
        )

        async def second_wake_queued() -> bool:
            result = await harness.execute(
                "SELECT count(*) FROM batch_jobs WHERE metadata->>'operation' = :operation",
                {"operation": CHILD_MESSAGE_WAKE_OPERATION},
            )
            return result.scalar_one() == 2

        await _until(second_wake_queued, "X's second wake job", harness)
        await asyncio.sleep(0.5)
        # X's second wake waits on its conversation, not on a global permit.
        assert wake_throttle.interim_wake_slot()._value == 1

        other = dataclasses.replace(harness, conversation_id=await harness.new_conversation())
        await other.root_turn("START-Y")
        await _until(
            lambda: any(_is_wake(call) and "Y only." in call.last_user_text() for call in harness.provider.calls),
            "Y's wake while X's first wake is held",
            harness,
        )
        assert not any(_is_wake(call) and "X second." in call.last_user_text() for call in harness.provider.calls)
    finally:
        first_wake_started.set()
        wake_gate.set()
    await _until(
        lambda: any(_is_wake(call) and "X second." in call.last_user_text() for call in harness.provider.calls),
        "X's second wake after the first",
        harness,
    )
    harness.assert_clean()


async def test_a_follow_up_that_cannot_be_enqueued_leaves_the_job_unfinished(children) -> None:
    """Fails when a completion whose follow-up could not be enqueued still commits the job and its transcript
    row as finished, which would leave a finished task the parent is never told about."""
    refuse_follow_ups = (
        "CREATE FUNCTION orch_refuse_follow_up() RETURNS trigger AS $$ "
        "BEGIN RAISE EXCEPTION 'outbox insert refused'; END $$ LANGUAGE plpgsql"
    )

    def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            if "START" in call.last_user_text() and not call.last_tool_results():
                return [ToolUse("ResearchAgent", {"message": "Quick job.", "blocking": False})]
            return ["noted"]
        return ["finished"]

    harness: BackgroundChildren = await children(script)
    await harness.execute(refuse_follow_ups)
    await harness.execute(
        "CREATE TRIGGER orch_refuse_follow_up BEFORE INSERT ON persistence_outbox FOR EACH ROW "
        f"WHEN (NEW.handler = '{HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP}') EXECUTE FUNCTION orch_refuse_follow_up()"
    )
    await harness.root_turn("START")
    (task_id,) = await harness.background_task_ids("ResearchAgent")
    call_id = await harness.call_id_of(task_id)
    await _until(
        lambda: any(call.agent == "ResearchAgent" for call in harness.provider.calls), "the child's turn", harness
    )
    assert await wait_for_call_inactive(call_id, timeout=SETTLE_TIMEOUT_SECONDS)

    assert (await harness.job(task_id))["status"] == "processing"
    parts = await harness.parts()
    (request,) = [part for part in parts if part.id == build_execution_part_id(harness.conversation_id, call_id)]
    assert request.status == "running"
    assert background_follow_up_seed_part_id(task_id) not in {part.id for part in parts}
    assert await _outbox_rows(harness, HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP) == []
    assert not any(_COMPLETION in call.last_user_text() for call in harness.provider.calls)
    harness.assert_clean()
