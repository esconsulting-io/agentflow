import asyncio
from unittest.mock import AsyncMock

import pytest

from framework.models.executable import Event
from framework.utils import sse as sse_utils
from framework.utils.sse import create_sse_response, try_acquire_sse_slot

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
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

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
