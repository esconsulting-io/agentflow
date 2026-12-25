"""Cross-worker shared state for detached-run idle governance.

A chat run is consumed in a background task so its answer persists for
reconnect after the originating browser SSE closes. The idle watchdog
(``app.endpoints.detached_stream._DetachedRunIdleWatchdog``) cancels a run
that is detached (no live SSE subscriber) and making no progress.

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
  bounds the last-detach idle-clock refresh to once per stall. The first
  drop-to-zero detach atomically claims it (``SET NX``) and refreshes the
  idle clock; later detaches with no genuine progress between find the key
  present and are no-ops, so a flaky client reconnecting across workers
  cannot reset the clock every reconnect. Genuine progress ``DEL``s it,
  re-arming a fresh single grace for the next stall. It is cluster-wide
  because the recovery-stream reconnect churn is load-balanced across
  workers — a per-process gate is defeated cross-worker.

Keys are TTL'd to the hard-ceiling duration (the grace key to the idle
window it guards) so an abandoned run's state is reclaimed even if the owning
worker dies without running cleanup.

Non-production installations without Redis may keep state in per-process maps
for single-worker use. Production-like deployments require shared subscriber
presence. Missing clients and count failures are unknown presence, never an
empty local map; attaches that cannot reach the shared store fail instead of
recording presence that another worker cannot read.
"""

from __future__ import annotations

import asyncio
import time
import uuid

from agentflow_core.config.settings import production_like_environment, settings, settings as settings_module
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.redis_pool import get_shared_redis, redis_key_segment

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
REDIS_CLEAR_TIMEOUT_SECONDS = 1.0


def _subscribers_key(root_call_id: str) -> str:
    return f"{_SUBSCRIBERS_KEY_PREFIX}{root_call_id}"


def _progress_key(root_call_id: str) -> str:
    return f"{_PROGRESS_KEY_PREFIX}{root_call_id}"


def _grace_key(root_call_id: str) -> str:
    return f"{_GRACE_KEY_PREFIX}{root_call_id}"


# Per-process state used when Redis is not configured. Subscriber tokens are
# kept per ``root_call_id`` so the count and token-scoped removal match the
# Redis semantics for a single worker.
class _LocalRunState:
    """Per-process fallback state, by root call id: subscriber tokens, last progress, grace refreshes."""

    __slots__ = ("grace_refreshed", "progress", "subscribers")

    def __init__(self) -> None:
        self.subscribers: dict[str, dict[str, float]] = {}
        self.progress: dict[str, float] = {}
        self.grace_refreshed: set[str] = set()

    def forget(self, root_call_id: str) -> None:
        self.subscribers.pop(root_call_id, None)
        self.progress.pop(root_call_id, None)
        self.grace_refreshed.discard(root_call_id)

    def reset(self) -> None:
        self.subscribers.clear()
        self.progress.clear()
        self.grace_refreshed.clear()


_local = _LocalRunState()


def _evict_stale_local(root_call_id: str, now: float) -> None:
    tokens = _local.subscribers.get(root_call_id)
    if not tokens:
        return
    cutoff = now - _STATE_TTL_SECONDS
    for token, score in list(tokens.items()):
        if score < cutoff:
            tokens.pop(token, None)
    if not tokens:
        _local.subscribers.pop(root_call_id, None)


async def _stamp_progress(root_call_id: str) -> None:
    """Stamp the run's last-progress wall-clock time (epoch seconds).

    Always records the stamp in the per-process map, then mirrors it to Redis
    when available. The local stamp is the fail-safe floor that
    :func:`seconds_since_progress` honours: the consume loop stamps progress
    and the idle poll reads it on the *same* worker (the watchdog is owned by
    the consuming worker), so a Redis write blip that leaves only the local
    stamp cannot let the poll judge a freshly-progressing run as idle.

    This bare stamp does not touch the detach-grace gate. ``note_progress``
    (genuine progress) re-arms the gate around it; the last-detach path stamps
    via this without re-arming, so its own one-shot grace is not cleared.
    """
    now = time.time()
    _local.progress[root_call_id] = now
    redis = await get_shared_redis()
    if redis is not None:
        try:
            await redis.set(_progress_key(root_call_id), str(now), ex=_STATE_TTL_SECONDS)
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; local stamp stands in
            logger.warning(
                "Detached-run progress stamp failed",
                event="detached_run_state.progress_stamp_failed",
                data={"root_call_id": root_call_id, **exception_log_data(exc)},
                exc_info=True,
            )


async def note_progress(root_call_id: str) -> None:
    """Record genuine consume-loop progress and re-arm a fresh detach grace.

    Stamps the idle clock (see :func:`_stamp_progress`) and clears the detach
    grace gate so the next stall gets one fresh idle-window grace. Clearing the
    cluster-wide gate is a Redis ``DEL`` (atomic, cross-worker) so a run that
    progresses on worker A re-arms the grace for a later last-detach on worker
    B; the per-process set is cleared only as the no-Redis fallback.
    """
    await _stamp_progress(root_call_id)
    redis = await get_shared_redis()
    if redis is not None:
        try:
            await redis.delete(_grace_key(root_call_id))
            return
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; fall back to local re-arm
            logger.warning(
                "Detached-run grace re-arm failed",
                event="detached_run_state.grace_rearm_failed",
                data={"root_call_id": root_call_id, **exception_log_data(exc)},
                exc_info=True,
            )
    _local.grace_refreshed.discard(root_call_id)


async def _refresh_idle_clock_on_last_detach(root_call_id: str) -> None:
    """Grant at most one idle-window grace when the last subscriber leaves.

    A run that was being watched and just lost its viewer is judged on a stale
    pre-watch progress mark unless the clock is refreshed; but refreshing on
    *every* drop-to-zero lets a client that reconnects in a tight loop reset
    the clock indefinitely (the recovery stream attaches+detaches per connect).

    The gate is shared across workers because the recovery stream's reconnect
    churn is load-balanced across them; a per-process gate would re-grant on
    every worker a flaky client reaches. The gate is a namespaced
    ``SET <grace_key> 1 NX EX``: only the worker that wins the atomic claim (the
    first last-detach of this stall, anywhere in the cluster) refreshes the
    shared idle clock. Genuine progress (:func:`note_progress`) ``DEL``s the
    key, re-arming a single fresh grace for the next stall. Without Redis, or
    when the claim fails, the per-process set is the gate.
    """
    redis = await get_shared_redis()
    if redis is not None:
        try:
            claimed = await redis.set(_grace_key(root_call_id), "1", nx=True, ex=_GRACE_TTL_SECONDS)
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; fall back to local gate
            logger.warning(
                "Detached-run grace claim failed",
                event="detached_run_state.grace_claim_failed",
                data={"root_call_id": root_call_id, **exception_log_data(exc)},
                exc_info=True,
            )
        else:
            # ``set ... nx=True`` returns truthy only when the key was absent —
            # i.e. this is the first last-detach of the current stall anywhere
            # in the cluster. A repeat detach (key already present) is a no-op.
            if claimed:
                await _stamp_progress(root_call_id)
            return
    if root_call_id in _local.grace_refreshed:
        return
    _local.grace_refreshed.add(root_call_id)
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
    stamped = _local.progress.get(root_call_id)
    redis = await get_shared_redis()
    if redis is not None:
        try:
            raw = await redis.get(_progress_key(root_call_id))
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; the local stamp stands in
            logger.warning(
                "Detached-run progress read failed",
                event="detached_run_state.progress_read_failed",
                data={"root_call_id": root_call_id, **exception_log_data(exc)},
                exc_info=True,
            )
            raw = None
        if raw is not None:
            try:
                redis_stamp = float(raw)
            except (TypeError, ValueError):
                logger.warning(
                    f"Detached-run progress stamp for {root_call_id} is unparseable ({raw!r}); "
                    f"treating as never-stamped",
                    event="detached_run_state.progress_stamp_unparseable",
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

    When Redis is configured a failed write raises: :func:`subscriber_count`
    reads only Redis then, so presence recorded anywhere else would be
    invisible to the idle watchdog. The caller receives no token and has
    nothing to detach.
    """
    token = uuid.uuid4().hex
    now = time.time()
    redis = await get_shared_redis()
    if redis is None:
        if settings_module.REDIS_URL or production_like_environment():
            raise ConnectionError("Shared detached-run subscriber presence is unavailable")
        _local.subscribers.setdefault(root_call_id, {})[token] = now
        return token
    try:
        async with asyncio.timeout(1), redis.pipeline(transaction=True) as pipe:
            pipe.zadd(_subscribers_key(root_call_id), {token: now})
            pipe.expire(_subscribers_key(root_call_id), _STATE_TTL_SECONDS)
            await pipe.execute()
    except Exception as exc:
        logger.warning(
            "Detached-run subscriber attach failed",
            event="detached_run_state.subscriber_attach_failed",
            data={"root_call_id": root_call_id, **exception_log_data(exc)},
        )
        raise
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
    redis = await get_shared_redis()
    if redis is not None:
        try:
            # ZADD XX|GT adds nothing when the token is gone and only raises an
            # existing score, never lowering one under a concurrent attach.
            async with redis.pipeline(transaction=True) as pipe:
                pipe.zadd(_subscribers_key(root_call_id), {token: now}, xx=True, gt=True)
                pipe.expire(_subscribers_key(root_call_id), _STATE_TTL_SECONDS)
                await pipe.execute()
        except Exception as exc:  # noqa: BLE001 — presence is best-effort; the next refresh retries
            logger.warning(
                "Detached-run subscriber refresh failed",
                event="detached_run_state.subscriber_refresh_failed",
                data={"root_call_id": root_call_id, **exception_log_data(exc)},
                exc_info=True,
            )
        return
    tokens = _local.subscribers.get(root_call_id)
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
    redis = await get_shared_redis()
    if redis is not None:
        try:
            await redis.zrem(_subscribers_key(root_call_id), token)
        except Exception as exc:  # noqa: BLE001 — the hard-ceiling TTL evicts a token a failed ZREM leaves behind
            logger.warning(
                "Detached-run subscriber detach failed",
                event="detached_run_state.subscriber_detach_failed",
                data={"root_call_id": root_call_id, **exception_log_data(exc)},
                exc_info=True,
            )
            return
        if await subscriber_count(root_call_id) == 0:
            await _refresh_idle_clock_on_last_detach(root_call_id)
        return
    tokens = _local.subscribers.get(root_call_id)
    if tokens is not None:
        tokens.pop(token, None)
        if not tokens:
            _local.subscribers.pop(root_call_id, None)
            await _refresh_idle_clock_on_last_detach(root_call_id)


# Fail-safe count returned when Redis is the source of truth but a count read
# fails: a positive value the idle poll reads as "a subscriber may be present",
# so a transient Redis blip cannot misreport a live cross-worker subscriber as
# detached and idle-cancel a watched run. The hard ceiling still bounds it.
_SUBSCRIBERS_UNKNOWN = 1


async def subscriber_count(root_call_id: str) -> int:
    """Return the live subscriber count across workers, evicting stale members.

    When Redis is configured but the count read fails, returns
    ``_SUBSCRIBERS_UNKNOWN`` rather than reading the per-process map, which
    holds no subscribers in that mode.
    """
    now = time.time()
    redis = await get_shared_redis()
    if redis is not None:
        try:
            async with asyncio.timeout(1):
                await redis.zremrangebyscore(_subscribers_key(root_call_id), "-inf", now - _STATE_TTL_SECONDS)
                return int(await redis.zcard(_subscribers_key(root_call_id)))
        except Exception as exc:  # noqa: BLE001 — tolerate Redis hiccups; fail safe (assume present)
            logger.warning(
                "Detached-run subscriber count failed",
                event="detached_run_state.subscriber_count_failed",
                data={"root_call_id": root_call_id, **exception_log_data(exc)},
                exc_info=True,
            )
            return _SUBSCRIBERS_UNKNOWN
    if settings_module.REDIS_URL or production_like_environment():
        return _SUBSCRIBERS_UNKNOWN
    _evict_stale_local(root_call_id, now)
    return len(_local.subscribers.get(root_call_id, {}))


async def clear_run_state(root_call_id: str) -> None:
    """Drop all shared state for a run that has terminated.

    Per-process state is dropped unconditionally — ``note_progress`` always
    keeps a local stamp as the fail-safe floor, so leaving it behind when Redis
    is up would leak a stale progress mark and grace gate into a later run that
    reuses the same ``root_call_id``.
    """
    try:
        redis = await get_shared_redis()
        if redis is not None:
            try:
                async with asyncio.timeout(REDIS_CLEAR_TIMEOUT_SECONDS):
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
                    "Detached-run state clear failed",
                    event="detached_run_state.clear_failed",
                    data={"root_call_id": root_call_id, **exception_log_data(exc)},
                    exc_info=True,
                )
                safe_increment("detached_run_state.clear_failed")
    finally:
        _local.forget(root_call_id)


def _reset_for_testing() -> None:
    """Drop all per-process fallback state. Tests call this between cases."""
    _local.reset()
