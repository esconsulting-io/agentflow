"""Detached-run governance tests: inactivity timeout + wall-clock hard ceiling.

A chat run is consumed in a background task so its answer persists for
reconnect even after the originating browser SSE closes. A detached run
that keeps emitting events must survive indefinitely (long autonomous jobs
must not be killed merely for being long while the user is away), but an
*abandoned* run that stops making progress, or one stuck in a runaway loop,
must not bill tokens forever.

These tests drive the real cancellation registry (``register_call`` /
``cancel_call`` / ``is_call_active``) — only the optional Redis mirror is
faked so the local registry is deterministic. No internal mocking of the
watchdog itself; progress is exercised through the real ``note_progress``
hook the consume loop calls per event.
"""

import asyncio
import fnmatch

import pytest

from app.endpoints import execution as exec_mod
from app.endpoints.execution import (
    _DETACHED_RUN_IDLE_WATCHDOGS,
    _DetachedSseRelay,
    _finish_detached_run_watchdog,
    _register_detached_run_watchdog,
    detached_run_subscriber_attached,
    detached_run_subscriber_detached,
)
from framework import cancellation as cancellation_module
from framework.cancellation import (
    ACTIVE_CALLS,
    deregister_call,
    is_call_active,
    register_call,
)

pytestmark = [pytest.mark.core, pytest.mark.slow]

# Sub-second so abandoned-run paths expire inside the test without slowing
# the suite; the production default is 120s.
_IDLE_SECONDS = 0.15
# Generous relative to the idle window for the inactivity tests so the
# ceiling never trips there; the dedicated ceiling test shrinks it.
_HARD_CEILING_SECONDS = 30.0


class _FakeRedis:
    def __init__(self):
        self.values: dict[str, str] = {}

    async def setex(self, key: str, _ttl: int, value: str) -> None:
        self.values[key] = value

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)

    async def scan_iter(self, pattern: str):
        for key in list(self.values):
            if fnmatch.fnmatch(key, pattern):
                yield key


@pytest.fixture(autouse=True)
def _clean_registries(monkeypatch):
    ACTIVE_CALLS.clear()
    _DETACHED_RUN_IDLE_WATCHDOGS.clear()

    redis = _FakeRedis()

    async def _get_redis():
        return redis

    monkeypatch.setattr(cancellation_module, "_get_redis", _get_redis)
    monkeypatch.setattr(exec_mod.settings, "DETACHED_RUN_IDLE_CANCEL_SECONDS", _IDLE_SECONDS)
    monkeypatch.setattr(exec_mod.settings, "DETACHED_RUN_HARD_CEILING_SECONDS", _HARD_CEILING_SECONDS)
    yield
    ACTIVE_CALLS.clear()
    _DETACHED_RUN_IDLE_WATCHDOGS.clear()


async def _wait_until(predicate, timeout: float):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


@pytest.mark.asyncio
async def test_detached_run_making_progress_is_not_cancelled():
    """(a) Detached + progress past the idle window -> NOT cancelled.

    The core fix: an actively-emitting detached run survives well beyond
    the inactivity window because each emitted event resets the progress
    mark the watchdog polls.
    """
    call_id = "idle-cancel-progressing"
    token = await register_call(call_id)
    try:
        watchdog = await _register_detached_run_watchdog(call_id)
        # No subscriber ever attaches — the run is detached. It keeps
        # emitting events (the real per-event hook the consume loop calls).
        deadline = asyncio.get_running_loop().time() + _IDLE_SECONDS * 6
        while asyncio.get_running_loop().time() < deadline:
            watchdog.note_progress()
            await asyncio.sleep(_IDLE_SECONDS / 4)
            assert not token.is_set(), "progressing detached run was cancelled"

        # Spanned many idle windows while detached, never cancelled.
        assert not token.is_set()
        assert await is_call_active(call_id) is True
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


@pytest.mark.asyncio
async def test_abandoned_detached_run_with_no_progress_is_cancelled():
    """(b) Detached + no progress for >= idle window -> cancelled.

    Registration arms the inactivity poll with the registration time as the
    initial progress mark, so a run that never attaches and never emits is
    cancelled via the real cancel_call path (the leak stays plugged).
    """
    call_id = "idle-cancel-no-progress"
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)
        assert not token.is_set()

        fired = await _wait_until(token.is_set, timeout=_IDLE_SECONDS * 8)
        assert fired, "watchdog did not cancel the abandoned no-progress run"
        assert token.is_set()
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


@pytest.mark.asyncio
async def test_reattach_within_window_disarms_then_rearms_on_final_detach():
    """(c) Reattach within the window -> not cancelled (preserved behavior).

    A subscriber attaching disarms the inactivity poll entirely; the last
    detach re-arms it with a fresh window.
    """
    call_id = "idle-cancel-reattach"
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)

        # Subscriber attaches before the armed clock expires -> disarmed.
        watchdog = await detached_run_subscriber_attached(call_id)
        assert watchdog is not None

        # Stays alive well past the idle window while attached (and not
        # emitting any progress — presence alone keeps it safe).
        await asyncio.sleep(_IDLE_SECONDS * 3)
        assert not token.is_set(), "attached run was cancelled while a subscriber was present"

        # Detach -> clock re-arms with a fresh window. Reattach before it
        # expires -> disarmed again.
        await detached_run_subscriber_detached(call_id)
        await asyncio.sleep(_IDLE_SECONDS / 2)
        assert not token.is_set()
        await detached_run_subscriber_attached(call_id)

        # The reattach disarmed the poll: still alive past another window.
        await asyncio.sleep(_IDLE_SECONDS * 3)
        assert not token.is_set(), "inactivity poll did not disarm on reattach"

        # Final detach with no reattach and no progress -> cancelled.
        await detached_run_subscriber_detached(call_id)
        fired = await _wait_until(token.is_set, timeout=_IDLE_SECONDS * 8)
        assert fired, "run not cancelled after final detach with no reattach"
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


@pytest.mark.asyncio
async def test_progressing_detached_run_exceeding_hard_ceiling_is_cancelled():
    """(d) Detached + actively progressing but past the hard ceiling -> cancelled.

    The wall-clock backstop is independent of progress and subscriber
    state: even a run emitting events every tick is cancelled once it
    exceeds the ceiling.
    """
    call_id = "idle-cancel-hard-ceiling"
    tiny_ceiling = _IDLE_SECONDS * 4
    # Ceiling well above the idle window so only the ceiling can fire here.
    exec_mod.settings.DETACHED_RUN_HARD_CEILING_SECONDS = tiny_ceiling
    exec_mod.settings.DETACHED_RUN_IDLE_CANCEL_SECONDS = tiny_ceiling * 10
    token = await register_call(call_id)
    try:
        watchdog = await _register_detached_run_watchdog(call_id)

        # Keep emitting progress so the inactivity timer can never trip;
        # only the wall-clock ceiling should cancel this run.
        async def _keep_progressing():
            while True:
                watchdog.note_progress()
                await asyncio.sleep(tiny_ceiling / 8)

        progress_task = asyncio.create_task(_keep_progressing())
        try:
            fired = await _wait_until(token.is_set, timeout=tiny_ceiling * 6)
            assert fired, "hard ceiling did not cancel a progressing detached run"
            assert token.is_set()
        finally:
            progress_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await progress_task
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


@pytest.mark.asyncio
async def test_run_completing_while_detached_is_not_cancelled_and_cleaned_up():
    """(e)+(f) Run completes while detached -> no cancel; tasks cleaned on finish().

    ``_finish_detached_run_watchdog`` mirrors the consume loop's ``finally``:
    durable finalization is preserved and neither the inactivity poll nor
    the hard-ceiling task is left dangling.
    """
    call_id = "idle-cancel-completes-first"
    token = await register_call(call_id)
    try:
        watchdog = await _register_detached_run_watchdog(call_id)
        # Detached the whole time (no subscriber). The run terminates on
        # its own before any window/ceiling elapses.
        watchdog.note_progress()
        await _finish_detached_run_watchdog(call_id)

        assert call_id not in _DETACHED_RUN_IDLE_WATCHDOGS
        assert not token.is_set()
        # No dangling tasks survive finish() — neither poll nor ceiling.
        assert watchdog._idle_task is None
        assert watchdog._ceiling_task is None

        # Even after the window and ceiling would have elapsed, nothing
        # cancels it: the still-active call stays active.
        await asyncio.sleep(_IDLE_SECONDS * 3)
        assert not token.is_set()
        assert await is_call_active(call_id) is True
    finally:
        await deregister_call(call_id)


@pytest.mark.asyncio
async def test_relay_stream_reports_subscriber_presence_to_watchdog():
    """The relay's stream() generator is the originating SSE attach/detach.

    Presence still disarms the inactivity poll; once the relay closes and
    the run makes no further progress it is cancelled.
    """
    call_id = "idle-cancel-relay-stream"
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)
        relay = _DetachedSseRelay(root_call_id=call_id, conversation_id="conv-relay")

        async def _drain():
            async for _ in relay.stream():
                pass

        consumer = asyncio.create_task(_drain())
        # Let stream() enter and report attach.
        await asyncio.sleep(_IDLE_SECONDS / 3)
        assert _DETACHED_RUN_IDLE_WATCHDOGS[call_id]._subscribers == 1

        # While the relay subscriber is attached the run is not cancelled.
        await asyncio.sleep(_IDLE_SECONDS * 2)
        assert not token.is_set()

        # Relay closes -> stream() finally reports detach -> poll re-arms.
        await relay.finish()
        await consumer
        fired = await _wait_until(token.is_set, timeout=_IDLE_SECONDS * 8)
        assert fired, "run not cancelled after relay subscriber detached"
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)
