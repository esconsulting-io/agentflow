import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from framework.models.executable import Event
from framework.streaming import capacity
from framework.streaming.capacity import try_acquire_sse_slot
from framework.streaming.response import create_sse_response

pytestmark = pytest.mark.unit


async def _consume_until_blocked(body_iterator):
    await anext(body_iterator)  # retry directive
    await anext(body_iterator)  # first event, enough for create_sse_response to learn root_call_id
    pending = asyncio.create_task(body_iterator.__anext__())
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending


@pytest.mark.asyncio
async def test_sse_disconnect_cancels_root_call_by_default(monkeypatch):
    cancel_call = AsyncMock(return_value=True)
    monkeypatch.setattr("framework.cancellation.cancel_call", cancel_call)

    async def event_generator():
        yield Event.start(call_id="root-call", name="Agent", role="agent", input={}, seq=0)
        await asyncio.Event().wait()

    lease = await try_acquire_sse_slot()
    assert lease is not None
    response = create_sse_response(event_generator(), sse_lease=lease)

    await _consume_until_blocked(response.body_iterator)

    cancel_call.assert_awaited_once_with("root-call")


@pytest.mark.asyncio
async def test_sse_disconnect_can_detach_without_cancelling_root_call(monkeypatch):
    cancel_call = AsyncMock(return_value=True)
    monkeypatch.setattr("framework.cancellation.cancel_call", cancel_call)

    async def event_generator():
        yield Event.start(call_id="root-call", name="Agent", role="agent", input={}, seq=0)
        await asyncio.Event().wait()

    lease = await try_acquire_sse_slot()
    assert lease is not None
    response = create_sse_response(event_generator(), cancel_on_disconnect=False, sse_lease=lease)

    await _consume_until_blocked(response.body_iterator)

    cancel_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_sse_cancelled_disconnect_releases_slot_once(monkeypatch):
    cancel_call = AsyncMock(return_value=True)
    monkeypatch.setattr("framework.cancellation.cancel_call", cancel_call)

    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(capacity, "_sse_semaphore", semaphore)

    async def event_generator():
        yield Event.start(call_id="root-call", name="Agent", role="agent", input={}, seq=0)
        await asyncio.Event().wait()

    lease = await try_acquire_sse_slot()
    assert lease is not None
    response = create_sse_response(event_generator(), sse_lease=lease)

    await _consume_until_blocked(response.body_iterator)

    assert lease.released is True
    next_lease = await try_acquire_sse_slot()
    assert next_lease is not None
    next_lease.release()
    cancel_call.assert_awaited_once_with("root-call")


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["eof", "error", "disconnect", "disconnect_eof", "disconnect_error"])
async def test_slow_sse_consumer_bounds_production_and_closes_source(monkeypatch, finish):
    """A stalled socket cannot eagerly consume the source; full-buffer teardown must settle."""
    cancel_call = AsyncMock(return_value=True)
    monkeypatch.setattr("framework.cancellation.cancel_call", cancel_call)
    produced = []
    source_closed = asyncio.Event()
    release = asyncio.Event()

    async def source():
        try:
            yield {"content": "first"}
            await release.wait()
            for index in range(1 if finish.startswith("disconnect_") else 20):
                produced.append(index)
                yield {"content": index}
            if finish.endswith("error"):
                raise ValueError("producer failed")
        finally:
            source_closed.set()

    response = create_sse_response(source())
    stream = response.body_iterator
    await anext(stream)  # retry directive
    assert '"first"' in await anext(stream)
    release.set()
    # A scheduling barrier lets the producer fill its buffer while delivery is paused.
    barrier = asyncio.Event()
    asyncio.get_running_loop().call_soon(barrier.set)
    await barrier.wait()
    try:
        assert len(produced) <= 2  # one buffered event and one blocked producer item
        if finish.startswith("disconnect"):
            closing = asyncio.create_task(stream.aclose())
            try:
                done, _ = await asyncio.wait({closing}, timeout=1)
                assert closing in done, "disconnect cleanup waited on a full event buffer"
                await closing
            finally:
                if not closing.done():
                    closing.cancel()
                    await closing
        else:
            frames = [frame async for frame in stream]
            values = [json.loads(frame.split("data: ", 1)[1]) for frame in frames]
            assert [value["content"] for value in values[:20]] == list(range(20))
            if finish == "error":
                assert values[-1]["type"] == "error"
            else:
                assert len(values) == 20
        await asyncio.wait_for(source_closed.wait(), timeout=1)
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_sse_source_cancellation_propagates_without_waiting_for_connection_timeout():
    async def source():
        yield {"content": "first"}
        raise asyncio.CancelledError()

    stream = create_sse_response(source()).body_iterator
    await anext(stream)
    await anext(stream)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(anext(stream), timeout=1)
