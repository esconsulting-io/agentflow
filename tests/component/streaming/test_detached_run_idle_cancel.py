"""Detached-run governance tests: inactivity timeout + wall-clock hard ceiling.

A chat run is consumed in a background task so its answer persists for
reconnect even after the originating browser SSE closes. A detached run
that keeps making progress must survive indefinitely (long autonomous jobs
must not be killed merely for being long while the user is away), but an
*abandoned* run that stops making progress, or one stuck in a runaway loop,
must not bill tokens forever.

These tests drive the real cancellation registry (``register_call`` /
``cancel_call`` / ``is_call_active``) and the real cross-worker shared-state
store (``framework.execution.detached_run_state``) backed by a fake Redis, so
subscriber presence and progress are exercised exactly as in production —
including the cross-worker case where presence recorded by one ``attach`` is
read by the watchdog poll without any in-process watchdog object linking them.
"""

import asyncio
import math
from types import SimpleNamespace

import pytest

from app.endpoints import detached_stream as exec_mod
from app.endpoints.detached_stream import (
    _DetachedSseRelay,
    _finish_detached_run_watchdog,
    _idle_watchdogs,
    _register_detached_run_watchdog,
    detached_run_note_progress,
    detached_run_subscriber_attached,
    detached_run_subscriber_detached,
)
from framework import cancellation as cancellation_module
from framework.cancellation import (
    active_calls,
    deregister_call,
    is_call_active,
    register_call,
)
from framework.execution import detached_run_state

# Sub-second so abandoned-run paths expire inside the test without slowing
# the suite; the production default is 120s.
_IDLE_SECONDS = 0.15
# Generous relative to the idle window for the inactivity tests so the
# ceiling never trips there; the dedicated ceiling test shrinks it.
_HARD_CEILING_SECONDS = 30.0


class _FakeRedis:
    """Minimal fake covering the ops detached_run_state + cancellation use.

    A single instance is shared across the test so distinct ``attach`` /
    poll call sites see the same state — modelling cross-worker Redis.
    """

    def __init__(self):
        self.strings: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        # Toggles to model transient single-op Redis failures: when set, the
        # named op raises while the connection is otherwise live (client is not
        # None), reproducing the write/read split-brain edge cases.
        self.fail_set = False
        self.fail_get = False
        self.fail_zcard = False

    # --- string ops (progress stamp + cancellation + grace gate) ---
    async def set(
        self,
        key: str,
        value: str,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
    ) -> bool | None:
        if self.fail_set:
            raise ConnectionError("injected set failure")
        # SET ... NX returns truthy only when the key was absent; the grace gate
        # relies on this to grant the one-shot refresh to exactly one caller.
        if nx and key in self.strings:
            return None
        self.strings[key] = value
        return True

    async def setex(self, key: str, _ttl: int, value: str) -> None:
        self.strings[key] = value

    async def get(self, key: str) -> str | None:
        if self.fail_get:
            raise ConnectionError("injected get failure")
        return self.strings.get(key)

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.strings.pop(key, None)
            self.zsets.pop(key, None)

    async def scan_iter(self, pattern: str):
        import fnmatch

        for key in list(self.strings):
            if fnmatch.fnmatch(key, pattern):
                yield key

    # --- sorted-set ops (subscriber presence) ---
    async def zadd(self, key: str, mapping: dict[str, float], *, xx: bool = False, gt: bool = False) -> None:
        members = self.zsets.setdefault(key, {})
        for member, score in mapping.items():
            if xx and member not in members:
                # XX: only update existing members; never add a new one.
                continue
            if gt and member in members and score <= members[member]:
                # GT: only raise an existing score, never lower it.
                continue
            members[member] = score

    async def zrem(self, key: str, member: str) -> None:
        members = self.zsets.get(key)
        if members is not None:
            members.pop(member, None)

    async def zcard(self, key: str) -> int:
        if self.fail_zcard:
            raise ConnectionError("injected zcard failure")
        return len(self.zsets.get(key, {}))

    async def zremrangebyscore(self, key: str, low, high) -> None:
        members = self.zsets.get(key)
        if not members:
            return
        low_v = -math.inf if low == "-inf" else float(low)
        high_v = math.inf if high == "+inf" else float(high)
        for member, score in list(members.items()):
            if low_v <= score <= high_v:
                members.pop(member, None)

    async def expire(self, key: str, _ttl: int) -> None:
        return None

    def pipeline(self, *, transaction: bool) -> "_FakePipeline":
        assert transaction is True
        return _FakePipeline(self)


class _FakePipeline:
    """Queues ``zadd`` / ``expire`` and applies them to the fake on ``execute``."""

    def __init__(self, redis: _FakeRedis):
        self._redis = redis
        self._queued: list = []

    async def __aenter__(self) -> "_FakePipeline":
        return self

    async def __aexit__(self, *_exc) -> None:
        self._queued.clear()

    def zadd(self, key: str, mapping: dict[str, float], *, xx: bool = False, gt: bool = False) -> None:
        self._queued.append(self._redis.zadd(key, mapping, xx=xx, gt=gt))

    def expire(self, key: str, ttl: int) -> None:
        self._queued.append(self._redis.expire(key, ttl))

    async def execute(self) -> list:
        queued, self._queued = self._queued, []
        return [await op for op in queued]


@pytest.fixture(autouse=True)
def detached_run_redis(monkeypatch):
    active_calls.calls.clear()
    _idle_watchdogs.by_root.clear()
    detached_run_state._reset_for_testing()

    redis = _FakeRedis()

    async def _get_redis():
        return redis

    monkeypatch.setattr(cancellation_module, "_get_redis", _get_redis)
    monkeypatch.setattr(detached_run_state, "get_shared_redis", _get_redis)
    monkeypatch.setattr(exec_mod.settings, "DETACHED_RUN_IDLE_CANCEL_SECONDS", _IDLE_SECONDS)
    monkeypatch.setattr(exec_mod.settings, "DETACHED_RUN_HARD_CEILING_SECONDS", _HARD_CEILING_SECONDS)
    yield redis
    active_calls.calls.clear()
    _idle_watchdogs.by_root.clear()
    detached_run_state._reset_for_testing()


async def _wait_until(predicate, timeout: float):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def _wait_until_async(predicate, timeout: float):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.01)
    return await predicate()


async def test_detached_run_making_progress_is_not_cancelled():
    """(a) Detached + progress past the idle window -> NOT cancelled.

    An actively-progressing detached run survives well beyond the inactivity
    window because each progress stamp resets the mark the watchdog polls.
    """
    call_id = "idle-cancel-progressing"
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)
        # No subscriber ever attaches — the run is detached. It keeps making
        # progress via the same shared-state hook the consume loop uses.
        deadline = asyncio.get_running_loop().time() + _IDLE_SECONDS * 6
        while asyncio.get_running_loop().time() < deadline:
            await detached_run_note_progress(call_id)
            await asyncio.sleep(_IDLE_SECONDS / 4)
            assert not token.is_set(), "progressing detached run was cancelled"

        assert not token.is_set()
        assert await is_call_active(call_id) is True
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


async def test_abandoned_detached_run_with_no_progress_is_cancelled():
    """(b) Detached + no progress for >= idle window -> cancelled.

    Registration stamps the initial progress mark, so a run that never
    attaches and never makes progress is cancelled via the real cancel_call
    path (the leak stays plugged).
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


async def test_idle_poll_continues_when_run_not_yet_active():
    """(item 1) Idle fire before the runtime call is active does not burn the poll.

    The watchdog is armed before ``agent.run`` makes the call active. If the
    detached prep phase outlasts the idle window the first idle fire finds no
    active call; the poll must reset progress and keep polling so the run is
    still governed once it becomes active — not left to the hard ceiling.
    """
    call_id = "idle-cancel-pre-active"
    # Register the watchdog WITHOUT registering the call: is_call_active is
    # False, so the first idle fire finds nothing to cancel.
    try:
        await _register_detached_run_watchdog(call_id)
        # Let several idle windows elapse while the call is not active. The
        # one-shot bug would have returned the poll on the first fire.
        await asyncio.sleep(_IDLE_SECONDS * 4)

        # Now the run becomes active (agent.run armed the runtime call) and
        # immediately goes quiet — the still-armed poll must cancel it.
        token = await register_call(call_id)
        fired = await _wait_until(token.is_set, timeout=_IDLE_SECONDS * 8)
        assert fired, "poll burned out before the run became active; idle cancel never fired"
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


async def test_cross_worker_subscriber_presence_disarms_idle_cancel():
    """(item 2a) A subscriber recorded in shared state keeps the run alive.

    Models a recovery-stream reconnect on a different worker: presence is
    recorded only in the shared store (no in-process attach on the consuming
    watchdog), yet the watchdog poll reads it and never idle-cancels. Detach
    re-exposes the run to the idle check.
    """
    call_id = "idle-cancel-cross-worker"
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)
        # Subscriber attaches via the shared store (the only worker-crossing
        # channel). No progress is ever stamped — presence alone must suffice.
        subscriber_token = await detached_run_subscriber_attached(call_id)

        await asyncio.sleep(_IDLE_SECONDS * 4)
        assert not token.is_set(), "watched run was idle-cancelled despite a cross-worker subscriber"

        # Detach -> run is now genuinely detached and quiet -> cancelled.
        await detached_run_subscriber_detached(call_id, subscriber_token)
        fired = await _wait_until(token.is_set, timeout=_IDLE_SECONDS * 8)
        assert fired, "run not cancelled after the last subscriber detached"
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


async def test_detach_without_attach_does_not_decrement_presence():
    """(item 3) A detach with an unrecognised token cannot drop a live subscriber.

    One subscriber is attached; a stray detach (a recovery stream that missed
    the attach window) calls detach with a bogus token. The live subscriber's
    presence must survive, so the run is not prematurely idle-cancelled.
    """
    call_id = "idle-cancel-stray-detach"
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)
        real_token = await detached_run_subscriber_attached(call_id)

        # Stray detach with a token that was never attached.
        await detached_run_subscriber_detached(call_id, "never-attached-token")
        assert await detached_run_state.subscriber_count(call_id) == 1

        # The real subscriber is still present -> not cancelled.
        await asyncio.sleep(_IDLE_SECONDS * 3)
        assert not token.is_set(), "stray detach dropped a live subscriber and the run was cancelled"

        await detached_run_subscriber_detached(call_id, real_token)
        assert await detached_run_state.subscriber_count(call_id) == 0
        fired = await _wait_until(token.is_set, timeout=_IDLE_SECONDS * 8)
        assert fired, "run not cancelled after the real subscriber detached"
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


async def test_reattach_within_window_keeps_run_alive():
    """Reattach within the window -> not cancelled (presence is cumulative).

    A subscriber attaching keeps the run alive; the last detach re-exposes it
    to the idle check, which fires once it stays quiet.
    """
    call_id = "idle-cancel-reattach"
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)
        first = await detached_run_subscriber_attached(call_id)

        await asyncio.sleep(_IDLE_SECONDS * 3)
        assert not token.is_set(), "attached run was cancelled while a subscriber was present"

        await detached_run_subscriber_detached(call_id, first)
        await asyncio.sleep(_IDLE_SECONDS / 2)
        assert not token.is_set()
        second = await detached_run_subscriber_attached(call_id)

        await asyncio.sleep(_IDLE_SECONDS * 3)
        assert not token.is_set(), "presence did not keep the run alive on reattach"

        await detached_run_subscriber_detached(call_id, second)
        fired = await _wait_until(token.is_set, timeout=_IDLE_SECONDS * 8)
        assert fired, "run not cancelled after final detach with no reattach"
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


async def test_progressing_detached_run_exceeding_hard_ceiling_is_cancelled():
    """(d) Detached + actively progressing but past the hard ceiling -> cancelled.

    The wall-clock backstop is independent of progress and subscriber state:
    even a run making progress every tick is cancelled once it exceeds the
    ceiling.
    """
    call_id = "idle-cancel-hard-ceiling"
    tiny_ceiling = _IDLE_SECONDS * 4
    # Ceiling well above the idle window so only the ceiling can fire here.
    exec_mod.settings.DETACHED_RUN_HARD_CEILING_SECONDS = tiny_ceiling
    exec_mod.settings.DETACHED_RUN_IDLE_CANCEL_SECONDS = tiny_ceiling * 10
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)

        async def _keep_progressing():
            while True:
                await detached_run_note_progress(call_id)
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


async def test_run_completing_while_detached_is_not_cancelled_and_cleaned_up():
    """(e)+(f) Run completes while detached -> no cancel; tasks + state cleaned.

    ``_finish_detached_run_watchdog`` mirrors the consume loop's ``finally``:
    durable finalization is preserved, neither the inactivity poll nor the
    hard-ceiling task is left dangling, and the shared run state is cleared.
    """
    call_id = "idle-cancel-completes-first"
    token = await register_call(call_id)
    try:
        watchdog = await _register_detached_run_watchdog(call_id)
        await detached_run_note_progress(call_id)
        await _finish_detached_run_watchdog(call_id)

        assert call_id not in _idle_watchdogs.by_root
        assert not token.is_set()
        assert watchdog._idle_task is None
        assert watchdog._ceiling_task is None
        # Shared state is reclaimed on finish.
        assert await detached_run_state.seconds_since_progress(call_id) is None
        assert await detached_run_state.subscriber_count(call_id) == 0

        await asyncio.sleep(_IDLE_SECONDS * 3)
        assert not token.is_set()
        assert await is_call_active(call_id) is True
    finally:
        await deregister_call(call_id)


async def test_finish_clears_local_run_state_when_redis_delete_stalls(detached_run_redis, monkeypatch):
    call_id = "idle-cancel-stalled-clear"
    detached_run_state._local.subscribers[call_id] = {"subscriber": 1.0}
    detached_run_state._local.progress[call_id] = 1.0
    detached_run_state._local.grace_refreshed.add(call_id)

    async def _stalled_delete(*_keys):
        await asyncio.Event().wait()

    monkeypatch.setattr(detached_run_redis, "delete", _stalled_delete)
    monkeypatch.setattr(detached_run_state, "_REDIS_CLEAR_TIMEOUT_SECONDS", 0.001)

    await asyncio.wait_for(_finish_detached_run_watchdog(call_id), timeout=0.1)

    assert call_id not in detached_run_state._local.subscribers
    assert call_id not in detached_run_state._local.progress
    assert call_id not in detached_run_state._local.grace_refreshed


async def test_relay_stream_reports_subscriber_presence_to_watchdog():
    """The relay's stream() generator is the originating SSE attach/detach.

    Presence keeps the run alive; once the relay closes and the run makes no
    further progress it is cancelled.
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

        # stream() enters and reports attach asynchronously; wait for presence.
        async def _has_subscriber() -> bool:
            return await detached_run_state.subscriber_count(call_id) == 1

        assert await _wait_until_async(_has_subscriber, timeout=_IDLE_SECONDS)

        # While the relay subscriber is attached the run is not cancelled.
        await asyncio.sleep(_IDLE_SECONDS * 2)
        assert not token.is_set()

        # Relay closes -> stream() finally reports detach -> idle check fires.
        await relay.finish()
        await consumer
        assert await detached_run_state.subscriber_count(call_id) == 0
        fired = await _wait_until(token.is_set, timeout=_IDLE_SECONDS * 8)
        assert fired, "run not cancelled after relay subscriber detached"
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


async def test_progress_write_blip_does_not_idle_cancel_progressing_run(detached_run_redis, monkeypatch):
    """(finding 1) A one-off progress write failure must not idle-cancel.

    ``note_progress`` mirrors to Redis but always keeps the local stamp; the
    watchdog poll runs on the same worker and reads the most recent of the two.
    A transient ``redis.set`` failure (Redis live, write blips) leaves only the
    local stamp — which must still keep a freshly-progressing run alive rather
    than letting the poll judge it on the older value resident in Redis.
    """
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(detached_run_state, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(exec_mod._DetachedRunIdleWatchdog, "_poll_interval", lambda _self: 0)
    polled = asyncio.Event()
    read_progress = detached_run_state.seconds_since_progress

    async def observe_progress(root_call_id):
        idle_for = await read_progress(root_call_id)
        polled.set()
        return idle_for

    monkeypatch.setattr(detached_run_state, "seconds_since_progress", observe_progress)
    call_id = "idle-cancel-write-blip"
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)
        # The shared mark is expired, but current progress survives locally.
        clock.now += _IDLE_SECONDS * 6
        detached_run_redis.fail_set = True
        await detached_run_note_progress(call_id)
        await asyncio.wait_for(polled.wait(), timeout=5)
        await asyncio.sleep(0)
        assert not token.is_set(), "write blip idle-cancelled a progressing run (split-brain)"
        assert await is_call_active(call_id) is True
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


@pytest.mark.parametrize("outage", ["count", "count_stalled", "client_missing", "production_missing_config"])
async def test_subscriber_count_read_failure_is_fail_safe(detached_run_redis, monkeypatch, outage):
    """(finding 3) A count read failure must not misreport a watcher as gone.

    A cross-worker subscriber lives only in Redis. When the count read fails
    while Redis is live, ``subscriber_count`` returns a fail-safe positive so
    the idle poll skips this tick instead of coercing the error to ``0`` and
    idle-cancelling a genuinely-watched run.
    """
    call_id = "idle-cancel-count-blip"
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)
        await detached_run_subscriber_attached(call_id)
        # Count reads fail for the whole window: the watcher is invisible to
        # the poll, which must treat "unknown" as present.
        if outage == "count":
            detached_run_redis.fail_zcard = True
        elif outage == "count_stalled":

            async def stalled(_key):
                await asyncio.Event().wait()

            monkeypatch.setattr(detached_run_redis, "zcard", stalled)
        else:

            async def unavailable():
                return None

            monkeypatch.setattr(detached_run_state, "get_shared_redis", unavailable)
            monkeypatch.setattr(
                detached_run_state.settings,
                "ENVIRONMENT",
                "production" if outage == "production_missing_config" else "development",
            )
            monkeypatch.setattr(
                detached_run_state.settings_module,
                "REDIS_URL",
                None if outage == "production_missing_config" else "redis://shared",
            )
            with pytest.raises(ConnectionError, match="Shared detached-run subscriber presence is unavailable"):
                await detached_run_subscriber_attached(call_id)
        assert await detached_run_state.subscriber_count(call_id) == 1
        await asyncio.sleep(_IDLE_SECONDS * 4)
        assert not token.is_set(), "count read failure coerced to 0 and idle-cancelled a watched run"
    finally:
        detached_run_redis.fail_zcard = False
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


async def test_reconnect_churn_grants_only_one_grace_window(detached_run_redis):
    """(finding 2) Repeated detach-to-zero cannot reset the idle clock forever.

    A stalled run (no consume-loop progress) whose only viewer reconnects in a
    tight loop must get at most ONE detach grace window, not a fresh one per
    reconnect — otherwise an abandoned run dodges idle-cancel until the hard
    ceiling. Each attach/detach cycle here is shorter than the idle window.
    """
    call_id = "idle-cancel-reconnect-churn"
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)
        # Churn: attach + immediate detach, repeated, each cycle well inside the
        # idle window and with NO genuine progress in between. Only the first
        # detach should refresh the clock; the rest are suppressed.
        for _ in range(6):
            sub = await detached_run_subscriber_attached(call_id)
            await detached_run_subscriber_detached(call_id, sub)
            await asyncio.sleep(_IDLE_SECONDS / 3)
            if token.is_set():
                break
        fired = await _wait_until(token.is_set, timeout=_IDLE_SECONDS * 4)
        assert fired, "reconnect churn reset the idle clock indefinitely (grace not gated)"
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


async def test_reconnect_churn_across_workers_grants_only_one_grace(detached_run_redis):
    """(finding 2, cross-worker) Churn load-balanced across workers gets ONE grace.

    The recovery stream's attach/detach churn is routed to whichever worker the
    LB picks per reconnect. The single shared ``fake_redis`` models that shared
    cluster; the per-process local gate is bypassed while Redis is present. A
    flaky client reconnecting "across N workers" must still claim the
    cluster-wide grace exactly ONCE — each drop-to-zero detach here observes the
    shared grace key and only the first refreshes the idle clock.

    Asserted structurally (not just by timing): the grace key exists after the
    first last-detach and the progress stamp is NOT re-advanced by later
    detaches, so the run still idle-cancels on schedule.
    """
    call_id = "idle-cancel-churn-cross-worker"
    grace_key = detached_run_state._grace_key(call_id)
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)

        # Worker 1 handles the first reconnect: attach then last-detach. This is
        # the first stall grace cluster-wide -> it claims the key and refreshes.
        sub_a = await detached_run_subscriber_attached(call_id)
        await detached_run_subscriber_detached(call_id, sub_a)
        assert grace_key in detached_run_redis.strings, "first last-detach did not claim the cluster grace"
        progress_after_first = await detached_run_state.seconds_since_progress(call_id)

        # Workers 2..N handle later reconnects against the SAME shared Redis. The
        # grace key is already present, so none re-refresh the shared idle clock.
        for _ in range(4):
            sub = await detached_run_subscriber_attached(call_id)
            await detached_run_subscriber_detached(call_id, sub)
        # The shared idle clock is no younger than after the first grace: later
        # cross-worker detaches did NOT re-stamp it (allowing for elapsed time,
        # seconds-since only grows).
        assert await detached_run_state.seconds_since_progress(call_id) >= progress_after_first

        fired = await _wait_until(token.is_set, timeout=_IDLE_SECONDS * 4)
        assert fired, "cross-worker churn dodged idle-cancel (grace not cluster-wide)"
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


async def test_genuine_progress_rearms_the_detach_grace(detached_run_redis):
    """(finding 2) A real progress event re-arms a fresh single detach grace.

    The grace gate is cleared by genuine consume-loop progress, so a run that
    progresses, loses a viewer, progresses again, then loses a viewer again
    gets a grace each time — the gate suppresses only back-to-back detaches
    with no progress between them.
    """
    call_id = "idle-cancel-grace-rearm"
    grace_key = detached_run_state._grace_key(call_id)
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)

        sub1 = await detached_run_subscriber_attached(call_id)
        await detached_run_subscriber_detached(call_id, sub1)  # grace #1
        assert grace_key in detached_run_redis.strings, "first detach did not claim the cluster grace"
        await asyncio.sleep(_IDLE_SECONDS / 2)
        assert not token.is_set()

        await detached_run_note_progress(call_id)  # real progress re-arms grace
        # Genuine progress DELetes the cluster-wide grace key, cross-worker.
        assert grace_key not in detached_run_redis.strings, "genuine progress did not re-arm the cluster grace"
        sub2 = await detached_run_subscriber_attached(call_id)
        await detached_run_subscriber_detached(call_id, sub2)  # grace #2 granted
        assert grace_key in detached_run_redis.strings, "re-armed grace was not re-claimed on the next detach"
        await asyncio.sleep(_IDLE_SECONDS / 2)
        assert not token.is_set(), "progress did not re-arm a fresh detach grace"

        fired = await _wait_until(token.is_set, timeout=_IDLE_SECONDS * 4)
        assert fired, "run not cancelled once the final grace window elapsed"
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


async def test_subscriber_refresh_reanchors_presence_score(detached_run_redis):
    """(finding 5) Refreshing a live subscriber bumps its eviction score.

    A continuously-attached viewer must re-anchor its presence so the
    hard-ceiling TTL sweep does not evict it mid-watch. ``refresh_subscriber``
    raises the member's score; an aggressive stale-eviction that would have
    dropped the original attach-time member now leaves the refreshed one.
    """
    call_id = "idle-cancel-presence-refresh"
    token = await register_call(call_id)
    try:
        await _register_detached_run_watchdog(call_id)
        sub = await detached_run_subscriber_attached(call_id)
        key = detached_run_state._subscribers_key(call_id)
        original_score = detached_run_redis.zsets[key][sub]

        await asyncio.sleep(0.02)
        await detached_run_state.refresh_subscriber(call_id, sub)
        assert detached_run_redis.zsets[key][sub] > original_score, "refresh did not re-anchor the score"

        # A refresh for a token that is gone must not resurrect it.
        await detached_run_state.refresh_subscriber(call_id, "never-attached")
        assert "never-attached" not in detached_run_redis.zsets[key]
        assert await detached_run_state.subscriber_count(call_id) == 1
        assert not token.is_set()
    finally:
        await _finish_detached_run_watchdog(call_id)
        await deregister_call(call_id)


async def test_explicit_local_presence_without_redis_keeps_attach_and_detach_contract(monkeypatch):
    async def unavailable():
        return None

    monkeypatch.setattr(detached_run_state, "get_shared_redis", unavailable)
    monkeypatch.setattr(detached_run_state.settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(detached_run_state.settings_module, "REDIS_URL", None)
    root = "local-presence"
    token = await detached_run_subscriber_attached(root)
    assert await detached_run_state.subscriber_count(root) == 1
    await detached_run_subscriber_detached(root, token)
    assert await detached_run_state.subscriber_count(root) == 0
