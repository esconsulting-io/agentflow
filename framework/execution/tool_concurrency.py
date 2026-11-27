"""Admission for tool operations across every branch and worker of a root execution.

Redis owns shared deployments. An installation without REDIS_URL is explicitly
process-local; a configured but unavailable Redis never falls back to local state.
Coordination waits do not enter this pool: a parent must not occupy the capacity
its children need to answer it. Turn and spend budgets own cumulative work.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import hashlib
from typing import Any
import uuid
import weakref

from config import settings
from framework.cancellation import await_with_cancellation
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.redis_pool import get_shared_redis

logger = get_logger()

_LEASE_SECONDS = 60
_RENEW_SECONDS = 20
_REDIS_TIMEOUT_SECONDS = 5
_POLL_SECONDS = 0.25

# Both keys share a Redis Cluster hash tag. Admission takes both capacities in
# one operation; a busy tenant never leaves a waiter holding a root permit.
_ACQUIRE = """
local time = redis.call('TIME')
local now = tonumber(time[1]) + tonumber(time[2]) / 1000000
for _, key in ipairs(KEYS) do redis.call('ZREMRANGEBYSCORE', key, '-inf', now) end
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) or
   redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[3]) then return 0 end
for _, key in ipairs(KEYS) do
    redis.call('ZADD', key, now + tonumber(ARGV[4]), ARGV[1])
    redis.call('EXPIRE', key, tonumber(ARGV[4]) * 2)
end
return 1
"""
_RENEW = """
local time = redis.call('TIME')
local now = tonumber(time[1]) + tonumber(time[2]) / 1000000
for _, key in ipairs(KEYS) do
    local expiry = redis.call('ZSCORE', key, ARGV[1])
    if not expiry or tonumber(expiry) <= now then return 0 end
end
for _, key in ipairs(KEYS) do
    redis.call('ZADD', key, now + tonumber(ARGV[2]), ARGV[1])
    redis.call('EXPIRE', key, tonumber(ARGV[2]) * 2)
end
return 1
"""
_RELEASE = """
for _, key in ipairs(KEYS) do
    redis.call('ZREM', key, ARGV[1])
    if redis.call('ZCARD', key) == 0 then redis.call('DEL', key) end
end
return 1
"""


class _LocalPool:
    def __init__(self) -> None:
        self.condition = asyncio.Condition()
        self.counts: dict[tuple[str, ...], int] = {}

    async def acquire(self, lease: _ToolSlot) -> None:
        async with self.condition:
            await self.condition.wait_for(
                lambda: (
                    self.counts.get(lease.scope, 0) < settings.TOOL_ROOT_CONCURRENCY_LIMIT
                    and self.counts.get((lease.tenant_id,), 0) < settings.TOOL_TENANT_CONCURRENCY_LIMIT
                )
            )
            for key in (lease.scope, (lease.tenant_id,)):
                self.counts[key] = self.counts.get(key, 0) + 1
            lease.acquired = True

    async def release(self, lease: _ToolSlot) -> None:
        if not lease.acquired:
            return
        async with self.condition:
            for key in (lease.scope, (lease.tenant_id,)):
                remaining = self.counts[key] - 1
                if remaining:
                    self.counts[key] = remaining
                else:
                    del self.counts[key]
            lease.acquired = False
            self.condition.notify_all()


_local_pools: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, weakref.ReferenceType[_LocalPool]] = (
    weakref.WeakKeyDictionary()
)


def _local_pool() -> _LocalPool:
    loop = asyncio.get_running_loop()
    reference = _local_pools.get(loop)
    pool = reference() if reference is not None else None
    if pool is None:
        pool = _LocalPool()
        _local_pools[loop] = weakref.ref(pool)
    return pool


class _ToolSlot:
    def __init__(self, tenant_id: str | None, root_call_id: str, tool_name: str, redis: Any) -> None:
        self.tenant_id = tenant_id if tenant_id is not None else "_standalone"
        self.scope = (self.tenant_id, root_call_id)
        self.tool_name = tool_name
        self.redis = redis
        self.local = _local_pool() if redis is None else None
        tenant = hashlib.sha256(self.tenant_id.encode()).hexdigest()
        root = hashlib.sha256(root_call_id.encode()).hexdigest()
        self.keys = (f"agentflow:tool_slots:{{{tenant}}}:root:{root}", f"agentflow:tool_slots:{{{tenant}}}:tenant")
        self.owner = str(uuid.uuid4())
        self.acquired = False

    def capacity_error(self, message: str) -> ToolError:
        return ToolError(
            (
                f"{message} The tool may have produced partial effects; inspect its state before retrying."
                if self.acquired
                else message
            ),
            tool_name=self.tool_name,
            error_type="TOOL_CAPACITY_LOST" if self.acquired else "TOOL_CAPACITY_UNAVAILABLE",
            is_retryable=not self.acquired,
        )

    async def eval(self, script: str, *args: object) -> int:
        try:
            return await asyncio.wait_for(self.redis.eval(script, 2, *self.keys, *args), timeout=_REDIS_TIMEOUT_SECONDS)
        except Exception as exc:
            raise self.capacity_error("Shared tool capacity is unavailable; the operation cannot continue.") from exc

    async def acquire(self) -> None:
        if self.local is not None:
            await self.local.acquire(self)
            return
        while not await self.eval(
            _ACQUIRE,
            self.owner,
            settings.TOOL_ROOT_CONCURRENCY_LIMIT,
            settings.TOOL_TENANT_CONCURRENCY_LIMIT,
            _LEASE_SECONDS,
        ):
            await asyncio.sleep(_POLL_SECONDS)
        self.acquired = True

    async def renew(self) -> None:
        while True:
            await asyncio.sleep(_RENEW_SECONDS)
            if not await self.eval(_RENEW, self.owner, _LEASE_SECONDS):
                raise self.capacity_error("Shared tool capacity ownership was lost; the operation cannot continue.")

    async def release(self) -> None:
        if self.local is not None:
            await self.local.release(self)
        else:
            # Release even after an interrupted acquire: Redis may have admitted
            # the owner before the caller observed its reply.
            await self.eval(_RELEASE, self.owner)
            self.acquired = False


@asynccontextmanager
async def tool_operation_slot(
    *, tenant_id: str | None, root_call_id: str, call_id: str, tool_name: str, cancellation_token: asyncio.Event | None
) -> AsyncIterator[None]:
    """Hold root and tenant capacity until the tool's coroutine/stream is drained."""
    redis = await get_shared_redis()
    if redis is None and settings.REDIS_URL:
        raise ToolError(
            "Shared tool capacity is unavailable; the operation did not start.",
            tool_name=tool_name,
            error_type="TOOL_CAPACITY_UNAVAILABLE",
            is_retryable=True,
        )
    slot = _ToolSlot(tenant_id, root_call_id, tool_name, redis)
    owner = asyncio.current_task()
    lost: ToolError | None = None
    heartbeat: asyncio.Task[None] | None = None

    async def renew() -> None:
        nonlocal lost
        try:
            await slot.renew()
        except ToolError as exc:
            lost = exc
            if owner is not None:
                owner.cancel()

    try:
        try:
            await await_with_cancellation(
                slot.acquire(),
                cancellation_token=cancellation_token,
                call_id=call_id,
                timeout=settings.TOOL_CONCURRENCY_WAIT_SECONDS,
            )
        except TimeoutError as exc:
            raise slot.capacity_error(
                "Timed out waiting for shared tool capacity; the operation did not start."
            ) from exc
        if slot.redis is not None:
            heartbeat = asyncio.create_task(renew())
        try:
            yield
        except asyncio.CancelledError:
            if lost is not None:
                raise lost from None
            raise
    finally:
        if heartbeat is not None:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
        try:
            await slot.release()
        except ToolError:
            # Cleanup cannot turn a known result into an ambiguous failed
            # action. Other admissions still fail closed; this lease expires.
            logger.warning(
                "Tool capacity release failed; the shared lease will expire", event="tool.capacity.release_failed"
            )
