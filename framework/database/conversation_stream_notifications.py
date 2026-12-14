"""Wake helpers for durable conversation snapshot streams."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Iterable
import contextlib
from dataclasses import dataclass
import inspect
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import exception_log_data
from framework.utils.loop_local import LoopLocal
from framework.utils.redis_pool import get_blocking_redis, get_shared_redis, redis_key_segment

logger = get_logger()
_MAX_LOCAL_WAKE_STATES = 10_000
_REDIS_WAKE_TTL_SECONDS = 86_400
_DEFAULT_WAIT_TIMEOUT_SECONDS = 300.0

# One wake is a single round trip: bump the generation, refresh its TTL, and
# publish the new value atomically. A subscriber that reads the counter after
# receiving the message never sees a value older than the one it was sent.
_WAKE_SCRIPT = """
local generation = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[1])
redis.call('PUBLISH', KEYS[2], tostring(generation))
return generation
"""


@dataclass(frozen=True)
class ConversationStreamWakeCursor:
    """Local/Redis generation captured before a stream probes durable state."""

    key: str
    local_generation: int
    redis_generation: int | None


class _LocalWakeState:
    def __init__(self) -> None:
        self.condition = asyncio.Condition()
        self.generation = 0


# Per loop (``asyncio.Condition`` is loop-bound): the most recently used wake states, at most _MAX_LOCAL_WAKE_STATES.
_local_wakes: LoopLocal[OrderedDict[str, _LocalWakeState]] = LoopLocal(OrderedDict)


def _tenant_segment(tenant_id: str | None = None) -> str:
    """Return the wake namespace for ``tenant_id``, else the tenant ``get_database`` would write to."""
    # connection imports postgresql, whose conversation-parts mixin imports this module.
    from framework.database.connection import (  # noqa: PLC0415  # LAYER-1: cycle via framework.database.connection
        resolved_tenant_name,
    )

    tenant_name = tenant_id if tenant_id is not None else resolved_tenant_name()
    if not tenant_name:
        raise RuntimeError(
            "Tenant is required for a conversation stream wake. "
            "Set tenant via Auth0 request context or set TENANT env var."
        )
    return redis_key_segment(tenant_name)


def _wake_key(conversation_id: str, *, tenant_id: str | None = None) -> str:
    return f"{_tenant_segment(tenant_id)}:{conversation_id}"


def _redis_counter_key(key: str) -> str:
    return f"agentflow:conversation_stream_wake:{key}:generation"


def _redis_channel(key: str) -> str:
    return f"agentflow:conversation_stream_wake:{key}"


def _local_state(key: str) -> _LocalWakeState:
    wakes = _local_wakes.get()
    state = wakes.get(key)
    if state is not None:
        wakes.move_to_end(key)
        return state

    while len(wakes) >= _MAX_LOCAL_WAKE_STATES:
        wakes.popitem(last=False)
    state = _LocalWakeState()
    wakes[key] = state
    return state


async def _redis_generation(redis: Any, key: str) -> int | None:
    try:
        value = await redis.get(_redis_counter_key(key))
    except Exception as exc:  # noqa: BLE001 - DB polling remains the source of truth.
        logger.debug(
            "Conversation stream wake generation read failed",
            event="conversation_stream.wake_generation_read_failed",
            data={"key": key, **exception_log_data(exc)},
            exc_info=True,
        )
        return None
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return None


async def capture_conversation_stream_wake_cursor(
    conversation_id: str,
    *,
    tenant_id: str | None = None,
) -> ConversationStreamWakeCursor:
    """Capture the current wake generation before checking the DB token."""

    key = _wake_key(conversation_id, tenant_id=tenant_id)
    state = _local_state(key)
    redis_generation: int | None = None
    redis = await get_shared_redis()
    if redis is not None:
        redis_generation = await _redis_generation(redis, key)
    return ConversationStreamWakeCursor(
        key=key,
        local_generation=state.generation,
        redis_generation=redis_generation,
    )


async def notify_conversation_stream_changed(
    conversation_id: str,
    *,
    tenant_id: str | None = None,
) -> None:
    """Wake conversation stream subscribers after durable conversation state commits.

    Callers must invoke this *after* the write's transaction commits and after
    releasing its DB session: a woken subscriber immediately re-reads the
    conversation, so notifying before the commit would advertise state it cannot
    yet see, and notifying inside the session would pin one of the few pooled
    connections across Redis I/O.
    """

    await notify_conversation_streams_changed([conversation_id], tenant_id=tenant_id)


async def notify_conversation_streams_changed(
    conversation_ids: Iterable[str],
    *,
    tenant_id: str | None = None,
) -> None:
    """Wake the subscribers of several conversations with one Redis round trip, under the same commit rules."""

    keys = sorted(
        {_wake_key(conversation_id, tenant_id=tenant_id) for conversation_id in conversation_ids if conversation_id}
    )
    if not keys:
        return
    for key in keys:
        state = _local_state(key)
        async with state.condition:
            state.generation += 1
            state.condition.notify_all()

    redis = await get_shared_redis()
    if redis is None:
        return
    try:
        wake = redis.register_script(_WAKE_SCRIPT)
        if len(keys) == 1:
            await wake(keys=[_redis_counter_key(keys[0]), _redis_channel(keys[0])], args=[_REDIS_WAKE_TTL_SECONDS])
            return
        async with redis.pipeline(transaction=False) as pipeline:
            for key in keys:
                await wake(
                    keys=[_redis_counter_key(key), _redis_channel(key)],
                    args=[_REDIS_WAKE_TTL_SECONDS],
                    client=pipeline,
                )
            await pipeline.execute()
    except Exception as exc:  # noqa: BLE001 - wake delivery should not fail the committed write.
        logger.debug(
            "Conversation stream wake publish failed",
            event="conversation_stream.wake_publish_failed",
            data={"key_count": len(keys), **exception_log_data(exc)},
            exc_info=True,
        )


async def wait_for_conversation_stream_change(
    cursor: ConversationStreamWakeCursor,
    *,
    timeout_seconds: float = _DEFAULT_WAIT_TIMEOUT_SECONDS,
) -> bool:
    """Wait until a captured generation changes, raising TimeoutError on timeout."""

    if timeout_seconds <= 0:
        raise asyncio.TimeoutError

    deadline = asyncio.get_running_loop().time() + timeout_seconds
    tasks = {
        asyncio.create_task(_wait_local(cursor, timeout_seconds)),
        asyncio.create_task(_wait_redis(cursor, timeout_seconds)),
    }
    try:
        while tasks:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            done, _pending = await asyncio.wait(tasks, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                raise asyncio.TimeoutError
            for task in done:
                tasks.discard(task)
                if task.result():
                    return True
        raise asyncio.TimeoutError
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def _wait_local(cursor: ConversationStreamWakeCursor, timeout_seconds: float) -> bool:
    state = _local_state(cursor.key)
    async with state.condition:
        if state.generation != cursor.local_generation:
            return True
        try:
            await asyncio.wait_for(
                state.condition.wait_for(lambda: state.generation != cursor.local_generation),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError:
            return False
        return True


async def _wait_redis(cursor: ConversationStreamWakeCursor, timeout_seconds: float) -> bool:
    # The subscription holds its connection for the whole wait, so it uses the blocking-command pool.
    redis = await get_blocking_redis()
    if redis is None:
        return False

    pubsub = None
    channel = _redis_channel(cursor.key)
    try:
        pubsub = redis.pubsub()
        await pubsub.subscribe(channel)
        current_generation = await _redis_generation(redis, cursor.key)
        if (
            cursor.redis_generation is not None
            and current_generation is not None
            and current_generation != cursor.redis_generation
        ):
            return True

        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=remaining)
            if message is not None:
                return True
    except Exception as exc:  # noqa: BLE001 - local wait/DB token still protect correctness.
        logger.debug(
            "Conversation stream wake subscribe failed",
            event="conversation_stream.wake_subscribe_failed",
            data={"key": cursor.key, **exception_log_data(exc)},
            exc_info=True,
        )
        return False
    finally:
        if pubsub is not None:
            await _close_pubsub(pubsub, channel)


async def _close_pubsub(pubsub: Any, channel: str) -> None:
    with contextlib.suppress(Exception):
        result = pubsub.unsubscribe(channel)
        if inspect.isawaitable(result):
            await result
    close = getattr(pubsub, "aclose", None) or getattr(pubsub, "close", None)
    if close is None:
        return
    with contextlib.suppress(Exception):
        result = close()
        if inspect.isawaitable(result):
            await result


__all__ = [
    "ConversationStreamWakeCursor",
    "capture_conversation_stream_wake_cursor",
    "notify_conversation_stream_changed",
    "notify_conversation_streams_changed",
    "wait_for_conversation_stream_change",
]
