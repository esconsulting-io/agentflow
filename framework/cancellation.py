"""
Central Cancellation Manager

Provides simple cooperative cancellation for agent executions.
Uses asyncio.Event as cancellation tokens for safe, cooperative cancellation.

Ownership: each registered call records the tenant and user that started it.
Callers of cancel/list pass their own tenant+user and the registry filters to
only those calls the caller actually owns. A caller passing (None, None)
acts as an admin wildcard — intended for internal paths like SSE disconnect
that cancel their own stream without re-resolving the owner.

Background jobs register with ``require_distributed=True``: with REDIS_URL
configured they cannot run without a renewed shared activity lease, so a
missing lease is proof that no replica still runs them. Ordinary foreground
calls keep the optional cross-process mirror and never depend on Redis.
"""

import asyncio
from collections.abc import Awaitable
import contextlib
from contextvars import Context
from dataclasses import dataclass
import json
import time
from typing import TypeVar
import uuid

from config.settings import settings, settings as config_settings
from framework.context.tool_context import get_tenant_id, get_user_id
from framework.execution_contract import (
    TERMINAL_OUTCOME_INCOMPLETE,
    TERMINAL_OUTCOME_USER_STOPPED,
    validate_terminal_outcome,
)
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import exception_log_data
from framework.utils import redis_pool
from framework.utils.redis_pool import redis_key_segment
from framework.utils.redis_scripts import get_redis_script

logger = get_logger()


@dataclass
class _ActiveCall:
    token: asyncio.Event
    registered_at: float
    tenant: str | None
    user_id: str | None
    generation: str | None = None
    poll_distributed: bool = False
    lease_deadline: float | None = None
    renew_at: float = 0.0
    terminal_outcome: str = TERMINAL_OUTCOME_USER_STOPPED


class _OwnedCancellationToken(asyncio.Event):
    """Keep the registration's terminal outcome readable after it deregisters."""

    def __init__(self, owner: _ActiveCall):
        super().__init__()
        self._owner = owner

    @property
    def terminal_outcome(self) -> str:
        return self._owner.terminal_outcome


# Global registry of active calls: call_id → _ActiveCall
class ActiveCallRegistry:
    """This worker's active calls, the lock that guards them, and the poller mirroring shared cancellations."""

    __slots__ = ("calls", "lock", "poll_task")

    def __init__(self) -> None:
        self.calls: dict[str, _ActiveCall] = {}
        self.lock = asyncio.Lock()
        # Rebuilt when it finished or belongs to another event loop.
        self.poll_task: asyncio.Task[None] | None = None


active_calls = ActiveCallRegistry()
_DISTRIBUTED_POLL_BATCH_SIZE = 128

_DISTRIBUTED_CANCEL_TTL_SECONDS = 24 * 3600
_DISTRIBUTED_ACTIVE_LEASE_SECONDS = 60
_DISTRIBUTED_ACTIVE_RENEW_SECONDS = 20

_ACTIVE_OWNER_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local active = cjson.decode(raw)
if active.generation ~= ARGV[1] then return 0 end
"""
_RENEW_ACTIVE_LUA = _ACTIVE_OWNER_LUA + "return redis.call('EXPIRE', KEYS[1], ARGV[2])"
_RETIRE_ACTIVE_LUA = _ACTIVE_OWNER_LUA + "return redis.call('DEL', KEYS[1])"


_DISTRIBUTED_KEY_NAMESPACE = redis_key_segment(settings.ENVIRONMENT)
_DISTRIBUTED_CANCEL_KEY_PREFIX = f"agentflow:{_DISTRIBUTED_KEY_NAMESPACE}:cancel:"
_DISTRIBUTED_ACTIVE_KEY_PREFIX = f"agentflow:{_DISTRIBUTED_KEY_NAMESPACE}:active_call:"


def cancelled_outcome(token: asyncio.Event) -> str:
    """The terminal outcome that set a ``register_call`` token (``user_stopped`` by default)."""
    return token.terminal_outcome if isinstance(token, _OwnedCancellationToken) else TERMINAL_OUTCOME_USER_STOPPED


class OperationCancelled(Exception):
    """Exception raised when an operation is cancelled.

    ``terminal_outcome`` comes from the in-process cancel registry when the
    caller omits it (guardrail blocks record ``blocked`` via ``cancel_call``).
    """

    def __init__(
        self,
        call_id: str,
        *,
        terminal_outcome: str | None = None,
        cancellation_token: asyncio.Event | None = None,
    ):
        self.call_id = call_id
        if terminal_outcome is not None:
            self.terminal_outcome = terminal_outcome
        elif cancellation_token is not None:
            self.terminal_outcome = cancelled_outcome(cancellation_token)
        else:
            active = active_calls.calls.get(call_id)
            self.terminal_outcome = active.terminal_outcome if active is not None else TERMINAL_OUTCOME_USER_STOPPED
        super().__init__(f"Operation {call_id} was cancelled")


_T = TypeVar("_T")


async def await_with_cancellation(
    awaitable: Awaitable[_T],
    *,
    cancellation_token: asyncio.Event | None,
    call_id: str,
    timeout: float | None = None,  # noqa: ASYNC109  # ASYNC-1[owned-deadline]: the function enforces this deadline itself
) -> _T:
    """Await work while racing it against a cooperative cancellation token."""
    if cancellation_token is None:
        if timeout is None:
            return await awaitable
        return await asyncio.wait_for(awaitable, timeout=timeout)

    runner_task = asyncio.ensure_future(awaitable)
    if cancellation_token.is_set():
        runner_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await runner_task
        raise OperationCancelled(call_id, cancellation_token=cancellation_token)

    cancel_task = asyncio.create_task(cancellation_token.wait())
    try:
        done, _pending = await asyncio.wait(
            {runner_task, cancel_task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if runner_task in done:
            return await runner_task
        if cancel_task in done:
            runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner_task
            raise OperationCancelled(call_id, cancellation_token=cancellation_token)

        runner_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await runner_task
        raise asyncio.TimeoutError
    finally:
        cancel_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancel_task
        if not runner_task.done():
            runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner_task


def _current_owner() -> tuple[str | None, str | None]:
    """Best-effort capture of (tenant, user) from the current request context.

    Returns `(None, None)` if the ContextVars aren't set — e.g. background
    workers running outside any request. Callers that need the owner must
    pass it explicitly.
    """

    return get_tenant_id(), get_user_id()


def _matches_owner(
    active: _ActiveCall,
    tenant: str | None,
    user_id: str | None,
) -> bool:
    """True if the caller's (tenant, user) is allowed to act on this call.

    Asymmetric: if the caller passes a concrete tenant/user, the active call
    must have MATCHING values. A call registered without owner info (None)
    can only be cancelled in admin mode (caller passes None/None); we
    deliberately refuse to let a concrete-identity caller cancel an unowned
    call so any user can't cancel a script-/worker-spawned background job.

    Caller-side None is a wildcard (admin/internal use), e.g. SSE disconnect
    cancelling its own stream without re-resolving the owner.
    """
    if tenant is not None and active.tenant != tenant:
        return False
    return not (user_id is not None and active.user_id != user_id)


def _cancel_key(call_id: str) -> str:
    return f"{_DISTRIBUTED_CANCEL_KEY_PREFIX}{call_id}"


def _active_key(call_id: str) -> str:
    return f"{_DISTRIBUTED_ACTIVE_KEY_PREFIX}{call_id}"


def _decode_redis_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


async def _get_redis():

    return await redis_pool.get_shared_redis()


async def _write_distributed_active_call(
    call_id: str,
    *,
    tenant: str | None,
    user_id: str | None,
    generation: str | None,
    ttl_seconds: int,
) -> bool:
    redis = await _get_redis()
    if redis is None:
        return False
    payload = json.dumps({"tenant": tenant, "user_id": user_id, "generation": generation}, separators=(",", ":"))
    await redis.setex(_active_key(call_id), ttl_seconds, payload)
    return True


async def _retire_distributed_active_call(call_id: str, generation: str | None) -> None:
    """Delete only this registration's activity key, never a replacement's."""
    redis = await _get_redis()
    if redis is None or generation is None:
        return
    await get_redis_script(redis, _RETIRE_ACTIVE_LUA)(keys=[_active_key(call_id)], args=[generation])


async def _read_distributed_active_call(call_id: str) -> _ActiveCall | None:
    redis = await _get_redis()
    if redis is None:
        return None
    raw = await redis.get(_active_key(call_id))
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError):
        return None
    return _ActiveCall(
        token=asyncio.Event(),
        registered_at=time.monotonic(),
        tenant=payload.get("tenant") if isinstance(payload, dict) else None,
        user_id=payload.get("user_id") if isinstance(payload, dict) else None,
        generation=payload.get("generation") if isinstance(payload, dict) else None,
    )


async def _set_distributed_cancel(
    call_id: str,
    generation: str | None = None,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
    terminal_outcome: str = TERMINAL_OUTCOME_USER_STOPPED,
) -> bool:
    redis = await _get_redis()
    if redis is None:
        return False
    validated_outcome = validate_terminal_outcome(terminal_outcome)
    if validated_outcome is None:
        raise ValueError("terminal_outcome is required for distributed cancellation")
    payload = json.dumps(
        {
            "generation": generation,
            "tenant": tenant,
            "user_id": user_id,
            "terminal_outcome": validated_outcome,
        },
        separators=(",", ":"),
    )
    await redis.setex(_cancel_key(call_id), _DISTRIBUTED_CANCEL_TTL_SECONDS, payload)
    return True


async def _distributed_cancel_outcome(
    call_id: str,
    generation: str | None = None,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
    require_owner: bool = False,
) -> str | None:
    redis = await _get_redis()
    if redis is None:
        return None
    return _parse_distributed_cancel_outcome(
        await redis.get(_cancel_key(call_id)), generation, tenant=tenant, user_id=user_id, require_owner=require_owner
    )


async def owned_call_cancellation_outcome(call_id: str, *, tenant: str, user_id: str) -> str | None:
    """Read a Stop across attempts of one already-authorized immutable run call.

    Only durable-run successors should use this: ordinary registrations retain
    their generation fence. Ownership still has to match the recorded marker.
    """
    if not call_id or not tenant or not user_id:
        raise ValueError("Retained cancellation requires exact call and owner identities")
    return await _distributed_cancel_outcome(call_id, tenant=tenant, user_id=user_id, require_owner=True)


def _parse_distributed_cancel_outcome(
    raw: object,
    generation: str | None,
    *,
    tenant: str | None,
    user_id: str | None,
    require_owner: bool = False,
) -> str | None:
    if not raw:
        return None

    try:
        raw_text = _decode_redis_text(raw)
    except UnicodeDecodeError:
        return None
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        payload = None

    if isinstance(payload, dict):
        payload_generation = payload.get("generation")
        if payload_generation is not None and not isinstance(payload_generation, str):
            return None
        if generation is not None and payload_generation is not None and payload_generation != generation:
            return None
        payload_tenant = payload.get("tenant")
        payload_user_id = payload.get("user_id")
        if tenant is not None and payload_tenant is not None and payload_tenant != tenant:
            return None
        if user_id is not None and payload_user_id is not None and payload_user_id != user_id:
            return None
        if require_owner and (payload_tenant != tenant or payload_user_id != user_id):
            return None
        raw_outcome = payload.get("terminal_outcome")
        if not isinstance(raw_outcome, str):
            return None
        try:
            return validate_terminal_outcome(raw_outcome)
        except ValueError:
            return None

    # Cancel markers written before the structured payload rollout contain
    # only the generation. They can remain in Redis for up to 24 hours.
    if require_owner:
        return None
    if generation is not None and raw_text != generation:
        return None
    return TERMINAL_OUTCOME_USER_STOPPED


async def _scan_distributed_active_calls() -> list[tuple[str, _ActiveCall]]:
    redis = await _get_redis()
    if redis is None:
        return []

    calls: list[tuple[str, _ActiveCall]] = []
    try:
        async for key in redis.scan_iter(f"{_DISTRIBUTED_ACTIVE_KEY_PREFIX}*"):
            key_text = _decode_redis_text(key)
            if not key_text.startswith(_DISTRIBUTED_ACTIVE_KEY_PREFIX):
                continue
            call_id = key_text.removeprefix(_DISTRIBUTED_ACTIVE_KEY_PREFIX)
            if not call_id:
                continue
            active = await _read_distributed_active_call(call_id)
            if active is not None:
                calls.append((call_id, active))
    except Exception as exc:  # noqa: BLE001 — Redis visibility is best-effort
        logger.debug(
            "Distributed active call scan failed",
            event="cancellation.distributed_scan_failed",
            data=exception_log_data(exc),
            exc_info=True,
        )
    return calls


async def _lose_activity_lease(call_id: str, token: asyncio.Event, reason: str) -> None:
    async with active_calls.lock:
        active = active_calls.calls.get(call_id)
        if active is None or active.token is not token or active.lease_deadline is None:
            return
        active.poll_distributed = False
        active.lease_deadline = None
        if not token.is_set():
            active.terminal_outcome = TERMINAL_OUTCOME_INCOMPLETE
            token.set()
    logger.error(f"Active-call lease {reason}: {call_id}", event="cancellation.activity_lease_lost")


async def _poll_distributed_cancellations() -> None:
    """Batch remote Stop and generation-fenced activity renewal once per worker."""
    while True:
        await asyncio.sleep(1.0)
        async with active_calls.lock:
            pending = [
                (call_id, active)
                for call_id, active in active_calls.calls.items()
                if active.poll_distributed and (active.lease_deadline is not None or not active.token.is_set())
            ]
        if not pending:
            return
        now = time.monotonic()
        for call_id, active in pending:
            if active.lease_deadline is not None and now >= active.lease_deadline:
                await _lose_activity_lease(call_id, active.token, "expired before renewal")
        pending = [(call_id, active) for call_id, active in pending if active.poll_distributed]
        try:
            # Bound the whole cycle even when a new leased call joins during a
            # foreground-only Redis read. No stalled mirror may starve renewal.
            timeout = min(
                [_DISTRIBUTED_ACTIVE_RENEW_SECONDS]
                + [
                    active.lease_deadline - time.monotonic()
                    for _, active in pending
                    if active.lease_deadline is not None
                ]
            )
            async with asyncio.timeout(timeout):
                redis = await _get_redis()
                if redis is None:
                    raise ConnectionError("Distributed cancellation Redis is unavailable")
                due = [(call_id, active) for call_id, active in pending if time.monotonic() >= active.renew_at]
                for offset in range(0, len(due), _DISTRIBUTED_POLL_BATCH_SIZE):
                    batch = due[offset : offset + _DISTRIBUTED_POLL_BATCH_SIZE]
                    renewal_started_at = time.monotonic()
                    pipeline = redis.pipeline(transaction=False)
                    for call_id, active in batch:
                        await get_redis_script(redis, _RENEW_ACTIVE_LUA)(
                            keys=[_active_key(call_id)],
                            args=[
                                active.generation,
                                _DISTRIBUTED_ACTIVE_LEASE_SECONDS
                                if active.lease_deadline is not None
                                else _DISTRIBUTED_CANCEL_TTL_SECONDS,
                            ],
                            client=pipeline,
                        )
                    renewed = await pipeline.execute()
                    if len(renewed) != len(batch):
                        raise ValueError("Redis activity renewal batch returned an unexpected result count")
                    lost = []
                    async with active_calls.lock:
                        for (call_id, active), result in zip(batch, renewed, strict=True):
                            if active_calls.calls.get(call_id) is not active:
                                continue
                            if active.lease_deadline is not None:
                                if result != 1 or time.monotonic() >= active.lease_deadline:
                                    lost.append((call_id, active))
                                    continue
                                # Authority starts at RPC dispatch, never at its
                                # potentially delayed completion.
                                active.renew_at = renewal_started_at + _DISTRIBUTED_ACTIVE_RENEW_SECONDS
                                active.lease_deadline = renewal_started_at + _DISTRIBUTED_ACTIVE_LEASE_SECONDS
                            else:
                                active.renew_at = renewal_started_at + _DISTRIBUTED_CANCEL_TTL_SECONDS / 2
                                if result != 1:
                                    logger.warning(
                                        "Foreground call's distributed activity mirror could not be renewed",
                                        event="cancellation.mirror_renewal_failed",
                                        data={"call_id": call_id},
                                    )
                    for call_id, active in lost:
                        await _lose_activity_lease(call_id, active.token, "ownership lost or renewal expired")
                markers_pending = [
                    (call_id, active)
                    for call_id, active in pending
                    if active.poll_distributed and not active.token.is_set()
                ]
                for offset in range(0, len(markers_pending), _DISTRIBUTED_POLL_BATCH_SIZE):
                    batch = markers_pending[offset : offset + _DISTRIBUTED_POLL_BATCH_SIZE]
                    markers = await redis.mget([_cancel_key(call_id) for call_id, _ in batch])
                    async with active_calls.lock:
                        for (call_id, active), marker in zip(batch, markers, strict=True):
                            if active_calls.calls.get(call_id) is not active or active.token.is_set():
                                continue
                            outcome = _parse_distributed_cancel_outcome(
                                marker, active.generation, tenant=active.tenant, user_id=active.user_id
                            )
                            if outcome is not None:
                                active.terminal_outcome = outcome
                                active.token.set()
                                logger.info(f"Distributed cancellation observed for call: {call_id}")
        except Exception as exc:  # noqa: BLE001 — local cancellation survives; shared leases expire below
            logger.debug(
                "Distributed cancellation poll failed",
                event="cancellation.distributed_poll_failed",
                data=exception_log_data(exc),
                exc_info=True,
            )
        async with active_calls.lock:
            expired = [
                (call_id, active)
                for call_id, active in active_calls.calls.items()
                if active.lease_deadline is not None and time.monotonic() >= active.lease_deadline
            ]
        for call_id, active in expired:
            await _lose_activity_lease(call_id, active.token, "expired before renewal")


async def register_call(
    call_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
    require_distributed: bool = False,
) -> asyncio.Event:
    """Register a new active call and return its cancellation token.

    The owning (tenant, user_id) is recorded at registration. Each field is
    auto-captured from the current request ContextVars independently if the
    caller didn't pass it — so `register_call(cid, tenant=t)` still picks up
    the caller's user identity, and vice versa.

    ``require_distributed`` is for background jobs that remote Stop must be
    able to settle. With REDIS_URL configured, a failed shared registration
    returns a token already set with the ``incomplete`` outcome; the job must
    not run invisibly to another replica's Stop.
    """
    if tenant is None or user_id is None:
        ctx_tenant, ctx_user = _current_owner()
        if tenant is None:
            tenant = ctx_tenant
        if user_id is None:
            user_id = ctx_user
    generation = uuid.uuid4().hex
    inserted = False
    try:
        async with active_calls.lock:
            if call_id in active_calls.calls:
                raise ValueError(f"Call already registered: {call_id}")
            registration = _ActiveCall(
                token=asyncio.Event(),
                registered_at=time.monotonic(),
                tenant=tenant,
                user_id=user_id,
                generation=generation,
            )
            cancellation_token = _OwnedCancellationToken(registration)
            registration.token = cancellation_token
            active_calls.calls[call_id] = registration
            inserted = True
        lease_deadline = registration.registered_at + _DISTRIBUTED_ACTIVE_LEASE_SECONDS
        try:
            async with asyncio.timeout(lease_deadline - time.monotonic() if require_distributed else None):
                distributed_active = await _write_distributed_active_call(
                    call_id,
                    tenant=tenant,
                    user_id=user_id,
                    generation=generation,
                    ttl_seconds=_DISTRIBUTED_ACTIVE_LEASE_SECONDS
                    if require_distributed
                    else _DISTRIBUTED_CANCEL_TTL_SECONDS,
                )
        except Exception as exc:  # noqa: BLE001 — optional mirror for foreground; leased calls fail closed below
            distributed_active = False
            logger.warning(
                "Distributed active-call registration failed",
                event="cancellation.distributed_registration_failed",
                data={"call_id": call_id, **exception_log_data(exc)},
                exc_info=True,
            )
        if require_distributed and config_settings.REDIS_URL and not distributed_active:
            registration.terminal_outcome = TERMINAL_OUTCOME_INCOMPLETE
            cancellation_token.set()
            logger.error(
                f"Background call cannot start without its shared activity lease: {call_id}",
                event="cancellation.activity_lease_missing",
            )
        if distributed_active:
            registration.lease_deadline = lease_deadline if require_distributed else None
            registration.renew_at = registration.registered_at + (
                _DISTRIBUTED_ACTIVE_RENEW_SECONDS if require_distributed else _DISTRIBUTED_CANCEL_TTL_SECONDS / 2
            )
            try:
                async with asyncio.timeout(lease_deadline - time.monotonic() if require_distributed else None):
                    terminal_outcome = await _distributed_cancel_outcome(
                        call_id,
                        generation,
                        tenant=tenant,
                        user_id=user_id,
                    )
            except Exception as exc:  # noqa: BLE001 — the poller retries the lookup
                terminal_outcome = None
                logger.warning(
                    "Queued cancellation lookup failed; continuing with poller",
                    event="cancellation.queued_lookup_failed",
                    data={"call_id": call_id, **exception_log_data(exc)},
                    exc_info=True,
                )
            if require_distributed and time.monotonic() >= lease_deadline:
                await _lose_activity_lease(call_id, cancellation_token, "expired during registration")
            else:
                async with active_calls.lock:
                    active = active_calls.calls.get(call_id)
                    if active is not None and active is registration:
                        if terminal_outcome is not None and not cancellation_token.is_set():
                            active.terminal_outcome = terminal_outcome
                            cancellation_token.set()
                        if require_distributed or not cancellation_token.is_set():
                            active.poll_distributed = True
                            if (
                                active_calls.poll_task is None
                                or active_calls.poll_task.done()
                                or active_calls.poll_task.get_loop() is not asyncio.get_running_loop()
                            ):
                                active_calls.poll_task = asyncio.create_task(
                                    _poll_distributed_cancellations(), context=Context()
                                )
    except BaseException:
        if inserted:
            async with active_calls.lock:
                active = active_calls.calls.get(call_id)
                if active is not None and active.token is cancellation_token:
                    active_calls.calls.pop(call_id, None)
            with contextlib.suppress(Exception):
                await _retire_distributed_active_call(call_id, generation)
        raise
    logger.debug(f"Registered active call: {call_id}")
    return cancellation_token


async def deregister_call(call_id: str) -> bool:
    """Remove a call from the active registry."""
    async with active_calls.lock:
        active = active_calls.calls.pop(call_id, None)
    if active is None:
        return False
    with contextlib.suppress(Exception):
        await _retire_distributed_active_call(call_id, active.generation)
    logger.debug(f"Deregistered active call: {call_id}")
    return True


async def cancel_call(
    call_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
    terminal_outcome: str = TERMINAL_OUTCOME_USER_STOPPED,
) -> bool:
    """Request cancellation of an active call.

    If `tenant` or `user_id` are provided, the call is only cancelled when the
    owner recorded at registration matches. Callers acting on behalf of a user
    MUST pass both so they can't cancel calls belonging to others.

    ``terminal_outcome`` is recorded on the local active call so cooperative
    ``OperationCancelled`` raises carry the correct reason (e.g. ``blocked``).
    """
    validated_outcome = validate_terminal_outcome(terminal_outcome)
    if validated_outcome is None:
        raise ValueError("terminal_outcome is required for cancellation")

    async with active_calls.lock:
        active = active_calls.calls.get(call_id)
        if active is not None and not _matches_owner(active, tenant, user_id):
            logger.warning(f"Cancellation of {call_id} denied for non-owner", event="cancellation.non_owner_denied")
            return False
        if active is not None:
            # Flip the token under the lock so a concurrent deregister/register
            # can't swap active_calls.calls[call_id] between the ownership check and set().
            active.terminal_outcome = validated_outcome
            active.token.set()
            generation = active.generation
        else:
            generation = None

    if active is None:
        try:
            distributed_active = await _read_distributed_active_call(call_id)
        except Exception as exc:  # noqa: BLE001 — Redis visibility is best-effort
            logger.debug(
                "Distributed active call lookup failed",
                event="cancellation.distributed_lookup_failed",
                data={"call_id": call_id, **exception_log_data(exc)},
                exc_info=True,
            )
            distributed_active = None
        if distributed_active is None:
            logger.warning(f"Attempted to cancel unknown call: {call_id}", event="cancellation.unknown_call")
            return False
        if not _matches_owner(distributed_active, tenant, user_id):
            logger.warning(f"Cancellation of {call_id} denied for non-owner", event="cancellation.non_owner_denied")
            return False
        try:
            delivered = await _set_distributed_cancel(
                call_id,
                distributed_active.generation,
                tenant=distributed_active.tenant,
                user_id=distributed_active.user_id,
                terminal_outcome=validated_outcome,
            )
        except Exception as exc:  # noqa: BLE001 — remote cancellation has no local fallback
            logger.warning(
                "Distributed cancellation delivery failed",
                event="cancellation.distributed_delivery_failed",
                data={"call_id": call_id, **exception_log_data(exc)},
                exc_info=True,
            )
            return False
        if not delivered:
            logger.warning(
                f"Distributed cancellation delivery unavailable for {call_id}",
                event="cancellation.distributed_delivery_unavailable",
            )
            return False
    else:
        with contextlib.suppress(Exception):
            await _set_distributed_cancel(
                call_id,
                generation,
                tenant=active.tenant,
                user_id=active.user_id,
                terminal_outcome=validated_outcome,
            )

    logger.info(f"Cancellation requested for call: {call_id}")
    return True


async def queue_call_cancellation(
    call_id: str,
    *,
    tenant: str,
    user_id: str,
    terminal_outcome: str = TERMINAL_OUTCOME_USER_STOPPED,
) -> bool:
    """Persist an owner-scoped stop request before a call registers.

    Callers must first authorize the durable run that owns ``call_id``. The
    next matching registration consumes this marker synchronously, closing
    the run-created/call-registered race without allowing cross-user stops.
    """
    try:
        return await _set_distributed_cancel(
            call_id,
            tenant=tenant,
            user_id=user_id,
            terminal_outcome=terminal_outcome,
        )
    except Exception:  # noqa: BLE001 — unavailable delivery must remain unconfirmed
        logger.warning(
            f"Queued cancellation delivery failed for {call_id}",
            event="cancellation.queued_delivery_failed",
            exc_info=True,
        )
        return False


async def deliver_call_cancellation(
    call_id: str,
    *,
    tenant: str,
    user_id: str,
    terminal_outcome: str = TERMINAL_OUTCOME_USER_STOPPED,
) -> bool:
    """Stop a live registration, or leave the tombstone its next registration consumes.

    Callers must first fence the durable row that owns ``call_id``. Returns
    ``False`` only when Redis is configured and neither delivery succeeded;
    without Redis there is no other replica to reach.
    """
    if await cancel_call(call_id, tenant=tenant, user_id=user_id, terminal_outcome=terminal_outcome):
        return True
    if not config_settings.REDIS_URL:
        return True
    return await queue_call_cancellation(call_id, tenant=tenant, user_id=user_id, terminal_outcome=terminal_outcome)


async def cancel_all_calls(
    *,
    tenant: str | None = None,
    user_id: str | None = None,
) -> list[str]:
    """Request cancellation of all calls matching `tenant`/`user_id`.

    Passing both None cancels every active call (admin use only).
    """
    async with active_calls.lock:
        items = [(cid, active) for cid, active in active_calls.calls.items() if _matches_owner(active, tenant, user_id)]
        for _, active in items:
            active.terminal_outcome = TERMINAL_OUTCOME_USER_STOPPED
            active.token.set()
    cancelled_calls = [cid for cid, _ in items]
    local_ids = set(cancelled_calls)
    for call_id, active in items:
        with contextlib.suppress(Exception):
            await _set_distributed_cancel(
                call_id,
                active.generation,
                tenant=active.tenant,
                user_id=active.user_id,
            )
    for call_id, active in await _scan_distributed_active_calls():
        if call_id in local_ids or not _matches_owner(active, tenant, user_id):
            continue
        try:
            delivered = await _set_distributed_cancel(
                call_id,
                active.generation,
                tenant=active.tenant,
                user_id=active.user_id,
            )
        except Exception as exc:  # noqa: BLE001 — remote cancellation has no local fallback
            logger.warning(
                "Distributed cancellation delivery failed",
                event="cancellation.distributed_delivery_failed",
                data={"call_id": call_id, **exception_log_data(exc)},
                exc_info=True,
            )
            continue
        if not delivered:
            logger.warning(
                f"Distributed cancellation delivery unavailable for {call_id}",
                event="cancellation.distributed_delivery_unavailable",
            )
            continue
        cancelled_calls.append(call_id)
    for call_id in cancelled_calls:
        logger.info(f"Cancellation requested for call: {call_id}")

    if cancelled_calls:
        logger.info(f"Requested cancellation for {len(cancelled_calls)} active calls")
    else:
        logger.info("No matching active calls to cancel")

    return cancelled_calls


async def get_active_calls(
    *,
    tenant: str | None = None,
    user_id: str | None = None,
) -> list[str]:
    """Return the call IDs the caller is allowed to see."""
    async with active_calls.lock:
        local = [cid for cid, active in active_calls.calls.items() if _matches_owner(active, tenant, user_id)]
    seen = set(local)
    for call_id, active in await _scan_distributed_active_calls():
        if call_id not in seen and _matches_owner(active, tenant, user_id):
            local.append(call_id)
            seen.add(call_id)
    return local


async def is_call_active(call_id: str) -> bool:
    """Check if a call is registered (under lock)."""
    async with active_calls.lock:
        if call_id in active_calls.calls:
            return True
    try:
        return await _read_distributed_active_call(call_id) is not None
    except Exception as exc:  # noqa: BLE001 — Redis visibility is best-effort
        logger.debug(
            "Distributed active call lookup failed",
            event="cancellation.distributed_lookup_failed",
            data={"call_id": call_id, **exception_log_data(exc)},
            exc_info=True,
        )
        return False


async def _call_activity_state(call_id: str, *, require_visibility: bool) -> bool | None:
    """Return active/inactive, or None when distributed visibility is unknown."""
    async with active_calls.lock:
        if call_id in active_calls.calls:
            return True
    try:
        if require_visibility and config_settings.REDIS_URL and await _get_redis() is None:
            return None
        return await _read_distributed_active_call(call_id) is not None
    except Exception as exc:  # noqa: BLE001 — unknown state must remain conservative for settlement waits
        logger.debug(
            "Distributed active call lookup failed",
            event="cancellation.distributed_lookup_failed",
            data={"call_id": call_id, **exception_log_data(exc)},
            exc_info=True,
        )
        return None


async def wait_for_call_inactive(
    call_id: str,
    *,
    timeout: float,  # noqa: ASYNC109  # ASYNC-1[owned-deadline]: the function enforces this deadline itself
    poll_interval: float = 0.05,
    require_visibility: bool = False,
) -> bool:
    """Wait for local and distributed registries to agree that a call is inactive.

    Returns ``True`` only after a known inactive observation. A transient
    distributed lookup failure is an unknown state and cannot satisfy the
    wait. ``False`` means this bounded wait expired; callers may retry.

    With ``require_visibility`` (background Stop settlement), a wait that ends
    with distributed state still unknown raises ``OperationCancelled`` with the
    ``incomplete`` outcome, so the caller defers instead of reading the
    outage as either active or finished.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout < 0:
        raise ValueError("timeout must be a non-negative number")
    if isinstance(poll_interval, bool) or not isinstance(poll_interval, int | float) or poll_interval <= 0:
        raise ValueError("poll_interval must be a positive number")

    deadline = time.monotonic() + float(timeout)
    while True:
        activity = await _call_activity_state(call_id, require_visibility=require_visibility)
        if activity is False:
            return True

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if activity is None and require_visibility:
                raise OperationCancelled(call_id, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE)
            return False
        await asyncio.sleep(min(float(poll_interval), remaining))
