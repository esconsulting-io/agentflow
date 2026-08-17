"""Cross-worker shared state for detached-run idle governance.

A chat run is consumed in a background task so its answer persists for
reconnect after the originating browser SSE closes. The idle watchdog
(``app.endpoints.execution._DetachedRunIdleWatchdog``) cancels a run that
is detached (no live SSE subscriber) AND making no progress.

Both inputs to that decision must be shared across API workers, because a
run consumed on worker A can be watched by a recovery-stream reconnect on
worker B, and the run's progress events are only observed on the worker
running the consume loop:

* **Subscriber presence** — a sorted set keyed by ``root_call_id`` whose
  members are unique per-subscriber tokens (relay or recovery stream) with
  the wall-clock attach time as the score. ``attach`` issues a token via
  ``ZADD``; ``detach`` removes that exact token via ``ZREM``. Counting is
  ``ZCARD`` after evicting members older than the hard-ceiling TTL (a worker
  that crashed mid-watch cannot pin a run alive forever). Because detach
  removes a specific token, a detach that never attached (or whose attach
  missed the watchdog) is a no-op — it cannot drive the count negative or
  decrement another subscriber's presence.

* **Last-progress timestamp** — a string keyed by ``root_call_id`` holding
  the epoch-seconds wall clock of the most recent progress signal. The
  consume loop stamps it per emitted event and on a coarse heartbeat while a
  tool call is mid-flight, so a single long-running tool that emits no
  events does not look idle. The watchdog reads it on a coarse poll.

* **Detach-grace one-shot gate** — a key keyed by ``root_call_id`` that
  bounds the last-detach idle-clock refresh to ONCE per stall. The first
  drop-to-zero detach atomically claims it (``SET NX``) and refreshes the
  idle clock; later detaches with no genuine progress between find the key
  present and are no-ops, so a flaky client reconnecting across workers
  cannot reset the clock every reconnect. Genuine progress ``DEL``s it,
  re-arming a fresh single grace for the next stall. It is cluster-wide
  because the recovery-stream reconnect churn is load-balanced across
  workers — a per-process gate is defeated cross-worker.

Keys are TTL'd to the hard-ceiling duration (the grace key to the idle
window it guards) so an abandoned run's state is
reclaimed even if the owning worker dies without running cleanup. When Redis
is unavailable the state falls back to a per-process map — correct for a
single worker, best-effort for multi-worker deployments without Redis
(matching ``request_dedup`` and the distributed SSE slot).
"""

from __future__ import annotations

import asyncio
import time
import uuid

from config.settings import settings
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.utils.redis_pool import redis_key_segment

logger = get_logger()


_KEY_NAMESPACE = redis_key_segment(settings.ENVIRONMENT)
_SUBSCRIBERS_KEY_PREFIX = f"agentflow:{_KEY_NAMESPACE}:detached_run_subscribers:"
_PROGRESS_KEY_PREFIX = f"agentflow:{_KEY_NAMESPACE}:detached_run_progress:"
_GRACE_KEY_PREFIX = f"agentflow:{_KEY_NAMESPACE}:detached_run_grace:"

# State lives at least as long as the run can: TTL to the hard ceiling so an
# abandoned run whose owning worker crashed has its keys reclaimed.
_STATE_TTL_SECONDS = int(settings.DETACHED_RUN_HARD_CEILING_SECONDS)

# The detach grace is a one-shot per stall: a single idle window's worth. Bound
# its key to the idle window (the stall it guards), not the hard ceiling — the
# grace must auto-expire and re-arm if a stall outlives one idle window without
# genuine progress, so a run that detaches, idle-cancels, but somehow survives
# the cancel is not left ungraced for the rest of its 6h ceiling. A floor keeps
# it positive even if the idle window is configured to zero.
_GRACE_TTL_SECONDS = max(1, int(settings.DETACHED_RUN_IDLE_CANCEL_SECONDS))
_REDIS_CLEAR_TIMEOUT_SECONDS = 1.0


def _subscribers_key(root_call_id: str) -> str:
    return f"{_SUBSCRIBERS_KEY_PREFIX}{root_call_id}"


def _progress_key(root_call_id: str) -> str:
    return f"{_PROGRESS_KEY_PREFIX}{root_call_id}"


def _grace_key(root_call_id: str) -> str:
    return f"{_GRACE_KEY_PREFIX}{root_call_id}"


async def _get_redis():
    from framework.utils.redis_pool import get_shared_redis

    return await get_shared_redis()


# Per-process fallback when Redis is unavailable. Subscriber tokens are kept
# per ``root_call_id`` so the count and token-scoped removal match the Redis
# semantics for a single worker.
_local_subscribers: dict[str, dict[str, float]] = {}
_local_progress: dict[str, float] = {}

# NO-REDIS LOCAL FALLBACK ONLY for the detach-grace one-shot gate. When Redis
# is present the gate is a cluster-wide ``SET NX`` key (see ``_grace_key``), so
# the "refresh the idle clock at most once per stall" guarantee holds across
# workers: the recovery stream's attach/detach churn is load-balanced across
# workers, and a per-process set would grant a fresh grace on each worker a
# flaky client reconnects to, defeating the bound the Redis migration closes.
# This map is the single-worker fallback, matching the module's local-fallback
# pattern for the other shared state.
_local_grace_refreshed: set[str] = set()


def _evict_stale_local(root_call_id: str, now: float) -> None:
    tokens = _local_subscribers.get(root_call_id)
    if not tokens:
        return
    cutoff = now - _STATE_TTL_SECONDS
    for token, score in list(tokens.items()):
        if score < cutoff:
            tokens.pop(token, None)
    if not tokens:
        _local_subscribers.pop(root_call_id, None)


async def _stamp_progress(root_call_id: str) -> None:
    """Stamp the run's last-progress wall-clock time (epoch seconds).

    Always records the stamp in the per-process map, then mirrors it to Redis
    when available. The local stamp is the fail-safe floor that
    :func:`seconds_since_progress` honours: the consume loop stamps progress
    and the idle poll reads it on the *same* worker (the watchdog is owned by
    the consuming worker), so a Redis write blip that leaves only the local
    stamp cannot let the poll judge a freshly-progressing run as idle.

    This bare stamp does NOT touch the detach-grace gate. ``note_progress``
    (genuine progress) re-arms the gate around it; the last-detach path stamps
    via this without re-arming, so its own one-shot grace is not cleared.
    """
    now = time.time()
    _local_progress[root_call_id] = now
    redis = await _get_redis()
    if redis is not None:
        try:
            await redis.set(_progress_key(root_call_id), str(now), ex=_STATE_TTL_SECONDS)
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; local stamp stands in
            logger.warning(f"Detached-run progress stamp failed for {root_call_id}: {exc}")


async def note_progress(root_call_id: str) -> None:
    """Record genuine consume-loop progress and re-arm a fresh detach grace.

    Stamps the idle clock (see :func:`_stamp_progress`) and clears the detach
    grace gate so the next stall gets one fresh idle-window grace. Clearing the
    cluster-wide gate is a Redis ``DEL`` (atomic, cross-worker) so a run that
    progresses on worker A re-arms the grace for a later last-detach on worker
    B; the per-process set is cleared only as the no-Redis fallback.
    """
    await _stamp_progress(root_call_id)
    redis = await _get_redis()
    if redis is not None:
        try:
            await redis.delete(_grace_key(root_call_id))
            return
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; fall back to local re-arm
            logger.warning(f"Detached-run grace re-arm failed for {root_call_id}: {exc}")
    _local_grace_refreshed.discard(root_call_id)


async def _refresh_idle_clock_on_last_detach(root_call_id: str) -> None:
    """Grant at most ONE idle-window grace when the last subscriber leaves.

    A run that was being watched and just lost its viewer is judged on a stale
    pre-watch progress mark unless the clock is refreshed; but refreshing on
    *every* drop-to-zero lets a client that reconnects in a tight loop reset
    the clock indefinitely (the recovery stream attaches+detaches per connect).

    The "only refresh once per stall" gate is CLUSTER-WIDE: the recovery
    stream's reconnect churn is load-balanced across workers, so a per-process
    gate would re-grant on every worker a flaky client reaches, defeating the
    bound. The gate is a namespaced ``SET <grace_key> 1 NX EX``: only the worker
    that wins the atomic claim (the first last-detach of this stall, anywhere in
    the cluster) refreshes the shared idle clock. Genuine progress
    (:func:`note_progress`) ``DEL``s the key, re-arming a single fresh grace for
    the next stall. Without Redis it falls back to the per-process set.
    """
    redis = await _get_redis()
    if redis is not None:
        try:
            claimed = await redis.set(_grace_key(root_call_id), "1", nx=True, ex=_GRACE_TTL_SECONDS)
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; fall back to local gate
            logger.warning(f"Detached-run grace claim failed for {root_call_id}: {exc}")
        else:
            # ``set ... nx=True`` returns truthy only when the key was absent —
            # i.e. this is the first last-detach of the current stall anywhere
            # in the cluster. A repeat detach (key already present) is a no-op.
            if claimed:
                await _stamp_progress(root_call_id)
            return
    if root_call_id in _local_grace_refreshed:
        return
    _local_grace_refreshed.add(root_call_id)
    await _stamp_progress(root_call_id)


async def seconds_since_progress(root_call_id: str) -> float | None:
    """Return wall-clock seconds since the last progress stamp.

    ``None`` means no progress has ever been stamped (the caller treats this
    as "just registered" via its own arm-time mark, not as infinitely idle).

    Uses the most recent of the Redis stamp and the per-process stamp so a
    progress write that reached only the local map (Redis write blip) is not
    overruled by an older value still resident in Redis — the split-brain that
    would idle-cancel a healthy progressing run on a one-off write failure.
    """
    now = time.time()
    stamped = _local_progress.get(root_call_id)
    redis = await _get_redis()
    if redis is not None:
        try:
            raw = await redis.get(_progress_key(root_call_id))
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; the local stamp stands in
            logger.warning(f"Detached-run progress read failed for {root_call_id}: {exc}")
            raw = None
        if raw is not None:
            try:
                redis_stamp = float(raw)
            except (TypeError, ValueError):
                logger.warning(
                    f"Detached-run progress stamp for {root_call_id} is unparseable ({raw!r}); "
                    f"treating as never-stamped"
                )
                redis_stamp = None
            if redis_stamp is not None:
                stamped = redis_stamp if stamped is None else max(stamped, redis_stamp)
    if stamped is None:
        return None
    return max(0.0, now - stamped)


async def attach_subscriber(root_call_id: str) -> str:
    """Record a subscriber and return its removal token.

    The token must be passed back to :func:`detach_subscriber`; only that
    exact token is removed, so a detach without a matching attach cannot
    corrupt another subscriber's presence or drive the count negative.
    """
    token = uuid.uuid4().hex
    now = time.time()
    redis = await _get_redis()
    if redis is not None:
        try:
            await redis.zadd(_subscribers_key(root_call_id), {token: now})
            await redis.expire(_subscribers_key(root_call_id), _STATE_TTL_SECONDS)
            return token
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; fall back to local
            logger.warning(f"Detached-run subscriber attach failed for {root_call_id}: {exc}")
    _local_subscribers.setdefault(root_call_id, {})[token] = now
    return token


async def refresh_subscriber(root_call_id: str, token: str) -> None:
    """Bump a still-connected subscriber's presence score to now (no-op if gone).

    Presence members are evicted once older than the hard-ceiling TTL so a
    crashed watcher cannot pin a run alive forever. A genuinely long-lived
    viewer (a recovery stream open near the hard ceiling) must re-anchor its
    score while it keeps iterating, or it would be evicted mid-watch and its
    run wrongly exposed to idle-cancel. Only re-scores a token already present,
    so a refresh racing an eviction or detach cannot resurrect a gone member.
    """
    now = time.time()
    redis = await _get_redis()
    if redis is not None:
        try:
            # GT keeps this monotonic and makes "member absent" observable: ZADD
            # XX|GT adds nothing when the token is gone and only raises an
            # existing score, never lowering one under a concurrent attach.
            await redis.zadd(_subscribers_key(root_call_id), {token: now}, xx=True, gt=True)
            await redis.expire(_subscribers_key(root_call_id), _STATE_TTL_SECONDS)
            return
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; presence stays best-effort
            logger.warning(f"Detached-run subscriber refresh failed for {root_call_id}: {exc}")
    tokens = _local_subscribers.get(root_call_id)
    if tokens is not None and token in tokens:
        tokens[token] = now


async def detach_subscriber(root_call_id: str, token: str) -> None:
    """Remove a previously-attached subscriber by its token (no-op if absent).

    When this drops the last subscriber the progress mark is refreshed once
    (see :func:`_refresh_idle_clock_on_last_detach`), so a run that was being
    watched and just lost its viewer gets a full inactivity window rather than
    being judged on a stale pre-watch mark — without letting a reconnect loop
    reset the clock on every drop-to-zero.
    """
    redis = await _get_redis()
    if redis is not None:
        try:
            await redis.zrem(_subscribers_key(root_call_id), token)
            if await subscriber_count(root_call_id) == 0:
                await _refresh_idle_clock_on_last_detach(root_call_id)
            return
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; fall back to local
            logger.warning(f"Detached-run subscriber detach failed for {root_call_id}: {exc}")
    tokens = _local_subscribers.get(root_call_id)
    if tokens is not None:
        tokens.pop(token, None)
        if not tokens:
            _local_subscribers.pop(root_call_id, None)
            await _refresh_idle_clock_on_last_detach(root_call_id)


# Fail-safe count returned when Redis is the source of truth but a count read
# fails: a positive value the idle poll reads as "a subscriber may be present",
# so a transient Redis blip cannot misreport a live cross-worker subscriber as
# detached and idle-cancel a watched run. The hard ceiling still bounds it.
_SUBSCRIBERS_UNKNOWN = 1


async def subscriber_count(root_call_id: str) -> int:
    """Return the live subscriber count across workers, evicting stale members.

    When Redis is the source of truth (a client exists) but the count read
    fails, returns a fail-safe positive (``subscribers unknown``) rather than
    falling through to the per-process map: a cross-worker subscriber lives
    only in Redis, so coercing a transient read error to the empty local map's
    ``0`` would expose a genuinely-watched run to idle-cancel.
    """
    now = time.time()
    redis = await _get_redis()
    if redis is not None:
        try:
            await redis.zremrangebyscore(_subscribers_key(root_call_id), "-inf", now - _STATE_TTL_SECONDS)
            return int(await redis.zcard(_subscribers_key(root_call_id)))
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; fail safe (assume present)
            logger.warning(f"Detached-run subscriber count failed for {root_call_id}: {exc}")
            return _SUBSCRIBERS_UNKNOWN
    _evict_stale_local(root_call_id, now)
    return len(_local_subscribers.get(root_call_id, {}))


async def clear_run_state(root_call_id: str) -> None:
    """Drop all shared state for a run that has terminated.

    Per-process state is dropped unconditionally — ``note_progress`` always
    keeps a local stamp as the fail-safe floor, so leaving it behind when Redis
    is up would leak a stale progress mark and grace gate into a later run that
    reuses the same ``root_call_id``.
    """
    try:
        redis = await _get_redis()
        if redis is not None:
            try:
                async with asyncio.timeout(_REDIS_CLEAR_TIMEOUT_SECONDS):
                    await redis.delete(
                        _subscribers_key(root_call_id),
                        _progress_key(root_call_id),
                        _grace_key(root_call_id),
                    )
            except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; local drop still runs
                # Orphaned keys are reclaimed by the hard-ceiling TTL, so a single
                # failed delete is self-healing — but a sustained failure stream is a
                # signal of Redis cluster instability that the TTL masks. Emit a
                # counter so monitoring has an alert path rather than only a log line.
                logger.warning(
                    f"Detached-run state clear failed for {root_call_id}: {exc}",
                    event="detached_run_state.clear_failed",
                )
                safe_increment("detached_run_state.clear_failed")
    finally:
        _local_subscribers.pop(root_call_id, None)
        _local_progress.pop(root_call_id, None)
        _local_grace_refreshed.discard(root_call_id)


def _reset_for_testing() -> None:
    """Drop all per-process fallback state. Tests call this between cases."""
    _local_subscribers.clear()
    _local_progress.clear()
    _local_grace_refreshed.clear()
