"""Unit tests for /chat-vs-follow-up serialization wiring.

2A's serializer covers follow-up-vs-follow-up; a live ``/chat`` turn calls
``Agent.run`` directly without it, so a background child→parent wake (a
follow-up) could race the user's own turn on the same conversation. The
``_serialized_chat_run`` wrapper closes that gap by holding the per-conversation
mutex for the duration of run consumption. These tests prove the wrapper
serializes same-conversation runs against a concurrent follow-up holder and
leaves different conversations independent — without standing up FastAPI.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import execution
from app.endpoints.execution import _serialized_chat_run
from framework.execution.runtime_context import RuntimeContext
from framework.utils import conversation_serializer
from framework.utils.conversation_serializer import serialize_conversation_follow_up

pytestmark = pytest.mark.unit


@pytest.fixture()
def _no_redis(monkeypatch):
    async def _none():
        return None

    monkeypatch.setattr(conversation_serializer, "get_shared_redis", _none)
    yield


async def _events(tag: str, marks: list[str], hold: float) -> AsyncIterator[str]:
    marks.append(f"enter-{tag}")
    await asyncio.sleep(hold)
    yield tag
    marks.append(f"exit-{tag}")


@pytest.mark.asyncio
async def test_chat_run_serializes_with_concurrent_follow_up(_no_redis):
    """A /chat run and a follow-up holder on the same conversation never overlap:
    the run's history mutation window is held under the same mutex."""
    marks: list[str] = []

    async def _follow_up_holder() -> None:
        async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
            marks.append("enter-follow_up")
            await asyncio.sleep(0.02)
            marks.append("exit-follow_up")

    async def _chat() -> list[str]:
        collected: list[str] = []
        async for event in _serialized_chat_run(
            tenant_id="t",
            conversation_id="conv-1",
            event_generator=_events("chat", marks, hold=0.02),
        ):
            collected.append(event)
        return collected

    follow_up_task = asyncio.create_task(_follow_up_holder())
    await asyncio.sleep(0)  # let the follow-up acquire first
    chat_events = await _chat()
    await follow_up_task

    assert chat_events == ["chat"]
    # The follow-up fully completes before the chat run's body enters (or vice
    # versa) — the two windows are disjoint, never interleaved.
    enter_follow_up = marks.index("enter-follow_up")
    exit_follow_up = marks.index("exit-follow_up")
    enter_chat = marks.index("enter-chat")
    assert exit_follow_up < enter_chat or marks.index("exit-chat") < enter_follow_up


@pytest.mark.asyncio
async def test_chat_run_emits_wait_status_when_follow_up_mutex_is_contended(_no_redis, monkeypatch):
    """A streaming /chat turn gets one visible status instead of heartbeat-only
    silence while a background follow-up owns the conversation mutex."""
    monkeypatch.setattr(execution, "_FOLLOW_UP_MUTEX_WAIT_STATUS_AFTER_SECONDS", 0.01)
    entered_follow_up = asyncio.Event()
    release_follow_up = asyncio.Event()

    async def _follow_up_holder() -> None:
        async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
            entered_follow_up.set()
            await release_follow_up.wait()

    follow_up_task = asyncio.create_task(_follow_up_holder())
    await asyncio.wait_for(entered_follow_up.wait(), timeout=1.0)

    stream = _serialized_chat_run(
        tenant_id="t",
        conversation_id="conv-1",
        event_generator=_events("chat", [], hold=0),
        wait_status_root_call_id="root-call",
    )
    released_follow_up = False
    try:
        wait_status = await asyncio.wait_for(stream.__anext__(), timeout=2.0)
        assert wait_status["type"] == "delta"
        assert wait_status["call_id"] == "root-call"
        assert wait_status["root_call_id"] == "root-call"
        assert wait_status["content"] == {
            "type": "tool_progress",
            "phase": "conversation_follow_up_wait",
            "status": "Waiting for a background update on this conversation to finish...",
            "conversation_id": "conv-1",
        }
        assert wait_status["metadata"]["content_type"] == "tool_progress"
        assert wait_status["metadata"]["live_output"] is True

        release_follow_up.set()
        released_follow_up = True
        assert await asyncio.wait_for(stream.__anext__(), timeout=1.0) == "chat"
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(stream.__anext__(), timeout=1.0)
    finally:
        await stream.aclose()
        if not released_follow_up:
            release_follow_up.set()
        await follow_up_task


@pytest.mark.asyncio
async def test_chat_run_does_not_emit_wait_status_when_follow_up_mutex_is_uncontended(_no_redis, monkeypatch):
    """The common uncontended path stays byte-for-byte boring for callers:
    no new status event appears unless the mutex wait crosses the grace period."""
    monkeypatch.setattr(execution, "_FOLLOW_UP_MUTEX_WAIT_STATUS_AFTER_SECONDS", 0.01)

    events = [
        event
        async for event in _serialized_chat_run(
            tenant_id="t",
            conversation_id="conv-1",
            event_generator=_events("chat", [], hold=0),
            wait_status_root_call_id="root-call",
        )
    ]

    assert events == ["chat"]


@pytest.mark.asyncio
async def test_chat_run_cancellation_while_waiting_does_not_strand_mutex(_no_redis, monkeypatch):
    """If the client disconnects after the wait status, the pending acquire is
    cancelled or released so the conversation mutex remains usable."""
    monkeypatch.setattr(execution, "_FOLLOW_UP_MUTEX_WAIT_STATUS_AFTER_SECONDS", 0.01)
    entered_follow_up = asyncio.Event()
    release_follow_up = asyncio.Event()

    async def _follow_up_holder() -> None:
        async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
            entered_follow_up.set()
            await release_follow_up.wait()

    follow_up_task = asyncio.create_task(_follow_up_holder())
    await asyncio.wait_for(entered_follow_up.wait(), timeout=1.0)

    stream = _serialized_chat_run(
        tenant_id="t",
        conversation_id="conv-1",
        event_generator=_events("chat", [], hold=0),
        wait_status_root_call_id="root-call",
    )
    try:
        wait_status = await asyncio.wait_for(stream.__anext__(), timeout=2.0)
        assert wait_status["content"]["phase"] == "conversation_follow_up_wait"
        await stream.aclose()
    finally:
        release_follow_up.set()
        await follow_up_task

    async def _acquire_after_cancel() -> bool:
        async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
            return True

    assert await asyncio.wait_for(_acquire_after_cancel(), timeout=1.0) is True


@pytest.mark.asyncio
async def test_chat_run_close_after_wait_status_releases_completed_acquire(_no_redis, monkeypatch):
    """If the lock is acquired while the generator is paused at the wait-status
    yield, closing the stream still releases the mutex."""
    monkeypatch.setattr(execution, "_FOLLOW_UP_MUTEX_WAIT_STATUS_AFTER_SECONDS", 0.01)
    entered_follow_up = asyncio.Event()
    release_follow_up = asyncio.Event()

    async def _follow_up_holder() -> None:
        async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
            entered_follow_up.set()
            await release_follow_up.wait()

    follow_up_task = asyncio.create_task(_follow_up_holder())
    await asyncio.wait_for(entered_follow_up.wait(), timeout=1.0)

    stream = _serialized_chat_run(
        tenant_id="t",
        conversation_id="conv-1",
        event_generator=_events("chat", [], hold=0),
        wait_status_root_call_id="root-call",
    )
    try:
        wait_status = await asyncio.wait_for(stream.__anext__(), timeout=2.0)
        assert wait_status["content"]["phase"] == "conversation_follow_up_wait"
        release_follow_up.set()
        await follow_up_task
        await asyncio.sleep(0.01)
        await stream.aclose()
    finally:
        release_follow_up.set()
        await follow_up_task

    async def _acquire_after_close() -> bool:
        async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
            return True

    assert await asyncio.wait_for(_acquire_after_close(), timeout=1.0) is True


@pytest.mark.asyncio
async def test_chat_runs_on_different_conversations_run_in_parallel(_no_redis):
    """Distinct conversations are independent — the wrapper does not serialize
    unrelated chats."""
    active = 0
    max_active = 0
    started = asyncio.Event()

    async def _events_blocking(conversation_id: str) -> AsyncIterator[str]:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        if active >= 2:
            started.set()
        await asyncio.wait_for(started.wait(), timeout=1.0)
        active -= 1
        yield conversation_id

    async def _chat(conversation_id: str) -> None:
        async for _event in _serialized_chat_run(
            tenant_id="t",
            conversation_id=conversation_id,
            event_generator=_events_blocking(conversation_id),
        ):
            pass

    await asyncio.gather(_chat("conv-1"), _chat("conv-2"))

    assert max_active == 2


@pytest.mark.asyncio
async def test_chat_run_refreshes_active_goal_prompt_under_serializer(_no_redis, monkeypatch):
    request_context = RuntimeContext()
    request_context.goal_mode_active = True
    checkpoint_target = SimpleNamespace(goal_id="goal_old", goal_version=1)
    snapshot = SimpleNamespace(goal=SimpleNamespace(id="goal_fresh", version=3))
    refresh = AsyncMock(return_value=snapshot)
    monkeypatch.setattr("app.endpoints.execution.refresh_active_goal_runtime_prompt_block", refresh)

    collected: list[str] = []
    async for event in _serialized_chat_run(
        tenant_id="t",
        conversation_id="conv-1",
        event_generator=_events("chat", [], hold=0),
        request_context=request_context,
        goal_checkpoint_target=checkpoint_target,
    ):
        collected.append(event)

    assert collected == ["chat"]
    refresh.assert_awaited_once_with(request_context, conversation_id="conv-1")
    assert checkpoint_target.goal_id == "goal_fresh"
    assert checkpoint_target.goal_version == 3


@pytest.mark.asyncio
async def test_chat_run_releases_mutex_when_consumption_raises(_no_redis):
    """A mid-run failure still releases the mutex so the next turn is not stranded."""

    async def _boom() -> AsyncIterator[str]:
        yield "first"
        raise ValueError("mid-run failure")

    with pytest.raises(ValueError, match="mid-run failure"):
        async for _event in _serialized_chat_run(
            tenant_id="t",
            conversation_id="conv-1",
            event_generator=_boom(),
        ):
            pass

    # The mutex is free: a fresh acquire on the same conversation runs immediately.
    ran = False
    async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
        ran = True
    assert ran is True
