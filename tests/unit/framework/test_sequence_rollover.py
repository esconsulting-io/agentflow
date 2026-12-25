"""Owned sequence rollover preserves asynchronous producers and concurrent child reservations."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agentflow_core import conversation_part_store
from agentflow_core.config import settings
from agentflow_core.execution import tool_concurrency
from agentflow_core.models.executable import (
    EventType,
    ExecutionContext,
    adopt_owned_seq_block,
    ensure_owned_seq_capacity,
)
from agentflow_core.tools.progress import ToolProgress
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool


async def test_delayed_rollover_coalesces_and_never_moves_back_past_a_child_adoption(monkeypatch):
    monkeypatch.setattr(conversation_part_store, "DEFAULT_SEQ_BLOCK_SIZE", 8)
    first_requested, release_first = asyncio.Event(), asyncio.Event()
    reservations = []

    async def reserve(_conversation_id, *, block_size=None):
        reservations.append(block_size)
        if len(reservations) == 1:
            first_requested.set()
            await release_first.wait()
            return 8
        assert block_size == 16
        return 16

    monkeypatch.setattr(conversation_part_store, "reserve_conversation_part_seq_block", reserve)
    context = ExecutionContext(call_id="root", conversation_id="owned-conversation", initial_seq=6, seq_block_end=8)
    rollovers = [asyncio.create_task(ensure_owned_seq_capacity(context)) for _ in range(5)]
    try:
        await asyncio.wait_for(first_requested.wait(), timeout=2)
        child_start = await adopt_owned_seq_block(context, child_block_size=8)
        assert child_start == 16 and context.seq_counter == 24 and context.seq_block_end == 32
        release_first.set()
        await asyncio.wait_for(asyncio.gather(*rollovers), timeout=2)
        assert reservations == [8, 16]
        assert context.next_seq() == 24 and context.seq_block_end == 32
    finally:
        release_first.set()
        for task in rollovers:
            task.cancel()
        await asyncio.gather(*rollovers, return_exceptions=True)


@pytest.fixture
def owned_sequence_store(monkeypatch):
    monkeypatch.setattr(conversation_part_store, "DEFAULT_SEQ_BLOCK_SIZE", 128)
    monkeypatch.setattr(settings.settings, "REDIS_URL", None)
    monkeypatch.setattr(tool_concurrency, "get_shared_redis", AsyncMock(return_value=None))
    # The first range belongs to the producer; another writer already owns the next one.
    state = {"next": 256, "ranges": [(0, 128)], "fail": False}

    async def reserve(_conversation_id, *, block_size=None):
        if state["fail"]:
            raise RuntimeError("sequence allocation unavailable")
        start = state["next"]
        state["next"] += block_size
        state["ranges"].append((start, start + block_size))
        return start

    monkeypatch.setattr(conversation_part_store, "reserve_conversation_part_seq_block", reserve)
    # Persistence is a separate ownership boundary; the real worker, stream,
    # allocator checks, backpressure and cancellation remain in this test.
    monkeypatch.setattr("agentflow_core.tools.tool.persist_live_stream_delta", AsyncMock())
    return state


async def test_stream_worker_rolls_over_while_its_consumer_is_paused(owned_sequence_store):
    invocations = 0
    produced_past_boundary, release_producer, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def work():
        nonlocal invocations
        invocations += 1
        try:
            for index in range(400):
                if index == 180:
                    produced_past_boundary.set()
                    await release_producer.wait()
                yield ToolProgress(phase="working", status=f"Step {index}")
            yield {"completed": True}
        finally:
            closed.set()

    instance = Tool(name="sequence_stream", description="Stream owned progress", func=work, auth="service")
    call_id, root = str(uuid4()), str(uuid4())
    events = []
    consumer_paused, resume_consumer = asyncio.Event(), asyncio.Event()

    async def consume():
        async for event in instance.run(
            "{}",
            runtime=build_tool_runtime_context(
                call_id=call_id, root_call_id=root, conversation_id="owned-conversation"
            ),
            initial_seq=0,
            seq_block_end=128,
        ):
            events.append(event)
            if event.metadata and event.metadata.content_type == "tool_progress" and not consumer_paused.is_set():
                consumer_paused.set()
                await resume_consumer.wait()

    task = asyncio.create_task(consume())
    produced = asyncio.create_task(produced_past_boundary.wait())
    producer_closed = asyncio.create_task(closed.wait())
    try:
        await asyncio.wait_for(consumer_paused.wait(), timeout=3)
        done, _pending = await asyncio.wait({produced, producer_closed}, timeout=3, return_when=asyncio.FIRST_COMPLETED)
        assert produced in done and not closed.is_set(), "producer exhausted its owned range before rollover"
        assert len(owned_sequence_store["ranges"]) >= 3
        release_producer.set()
        resume_consumer.set()
        await asyncio.wait_for(task, timeout=5)
    finally:
        release_producer.set()
        resume_consumer.set()
        if not task.done():
            task.cancel()
        produced.cancel()
        producer_closed.cancel()
        await asyncio.gather(task, produced, producer_closed, return_exceptions=True)
    assert invocations == 1 and closed.is_set()
    assert not [event for event in events if event.type == EventType.ERROR]
    progress = [event for event in events if event.metadata and event.metadata.content_type == "tool_progress"]
    assert len(progress) == 400
    [terminal] = [event for event in events if event.type == EventType.END]
    assert terminal.content["result"] == {"completed": True}
    seqs = [event.seq for event in events if event.seq is not None]
    assert seqs == sorted(set(seqs))
    assert all(any(start <= seq < end for start, end in owned_sequence_store["ranges"]) for seq in seqs)
    assert not any(128 <= seq < 256 for seq in seqs)


async def test_failed_rollover_closes_a_partial_stream_without_reexecuting_the_operation(owned_sequence_store):
    invocations = 0
    closed = asyncio.Event()

    async def mutate_then_stream():
        nonlocal invocations
        invocations += 1
        try:
            for index in range(200):
                if index == 10:
                    owned_sequence_store["fail"] = True
                yield ToolProgress(phase="working", status=f"Partial {index}")
            yield {"must_not_complete": True}
        finally:
            closed.set()

    instance = Tool(
        name="partial_sequence_stream",
        description="Fail a later sequence grant",
        func=mutate_then_stream,
        auth="service",
    )
    events = [
        event
        async for event in instance.run(
            "{}",
            runtime=build_tool_runtime_context(
                call_id=str(uuid4()), root_call_id=str(uuid4()), conversation_id="owned-conversation"
            ),
            initial_seq=0,
            seq_block_end=128,
        )
    ]
    [error] = [event for event in events if event.type == EventType.ERROR]
    assert error.content["error_type"] == "RuntimeError"
    assert not [event for event in events if event.type == EventType.END]
    assert invocations == 1 and closed.is_set()
    assert owned_sequence_store["ranges"] == [(0, 128)]
