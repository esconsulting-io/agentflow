"""Cross-process transport for approval requests and decisions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
from datetime import datetime, timedelta, timezone
from enum import IntEnum
import time
from typing import Any, Protocol

from agentflow_core.config.settings import settings
from agentflow_core.context.tool_context import service_principal_context
from agentflow_core.database.connection import require_resolved_tenant_name, tenant_context
from agentflow_core.models.approval_models import ApprovalRequest, ApprovalResponse, ApprovalStatus
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.redis_scripts import get_redis_script

logger = get_logger()

_REDIS_REQUEST_PREFIX = "agentflow:approval:request:"
_REDIS_RESPONSE_PREFIX = "agentflow:approval:response:"
_REDIS_GLOBAL_TENANT = "_global"
_REDIS_ORPHAN_CLAIM = "agentflow:approval:orphan-claim:v1"
_REDIS_REQUEST_LIVENESS_TTL_SECONDS = 300
# How often a waiting process re-asserts its pending requests; must stay well under the liveness TTL.
REDIS_REQUEST_HEARTBEAT_SECONDS = 30
_REDIS_RETRY_MAX_SECONDS = 30.0
_RESPOND_TO_OWNED_REQUEST_SCRIPT = """
local current = redis.call("GET", KEYS[1])
if not current or current == ARGV[1] then
    return 0
end
local ttl = redis.call("TTL", KEYS[1])
if ttl <= 0 then
    ttl = tonumber(ARGV[3])
end
if redis.call("SET", KEYS[2], ARGV[2], "EX", ttl, "NX") then
    return 1
end
return 2
"""
_HEARTBEAT_OWNED_LEASE_SCRIPT = """
local current = redis.call("GET", KEYS[1])
if current == ARGV[1] then
    return redis.call("EXPIRE", KEYS[1], ARGV[2])
end
if not current then
    redis.call("SET", KEYS[1], ARGV[1], "EX", ARGV[2])
    return 2
end
return 0
"""
_REMOTE_RESPONSE_STATUSES = frozenset(
    {
        ApprovalStatus.APPROVED,
        ApprovalStatus.DENIED,
        ApprovalStatus.CANCELLED,
    }
)


class _LeaseHeartbeatStatus(IntEnum):
    BLOCKED = 0
    REFRESHED = 1
    RESTORED = 2


class RemoteApprovalOutcome(IntEnum):
    """How a decision for another process's approval ended; 0-2 are the respond script's return codes."""

    NO_OWNER = 0
    ACCEPTED = 1
    ALREADY_DECIDED = 2
    UNAVAILABLE = 3


class ApprovalCoordinationOwner(Protocol):
    pending_requests: dict[str, ApprovalRequest]
    response_futures: dict[str, asyncio.Future[ApprovalResponse]]

    def _request_tenant(self, request_id: str) -> str | None: ...

    async def _resolve_request(
        self,
        request: ApprovalRequest,
        response: ApprovalResponse,
    ) -> ApprovalResponse | None: ...

    async def _settle_orphaned_waiter(self, request: ApprovalRequest, *, reason: str) -> None: ...

    async def _settle_waiter_from_durable_terminal(self, request_id: str) -> bool | None: ...


class ApprovalRedisCoordinator:
    """Own Redis leases, mirrored decisions, and the process polling task."""

    def __init__(
        self,
        owner: ApprovalCoordinationOwner,
        *,
        coordination_required: Callable[[], bool],
        get_redis: Callable[[], Awaitable[Any | None]],
    ) -> None:
        self.owner = owner
        self.coordination_required = coordination_required
        self.get_redis = get_redis
        self.task: asyncio.Task[None] | None = None
        self.unconfirmed_lease_restore_ids: set[str] = set()

    @staticmethod
    def ttl_seconds(timeout_seconds: int | None, escalate_on_timeout: bool) -> int:
        if timeout_seconds is None:
            return _REDIS_REQUEST_LIVENESS_TTL_SECONDS
        multiplier = 2 if escalate_on_timeout else 1
        return max(int(timeout_seconds) * multiplier + 60, 60)

    @staticmethod
    def lease_absence_can_orphan(request: ApprovalRequest) -> bool:
        return datetime.now(timezone.utc) - request.timestamp >= timedelta(seconds=_REDIS_REQUEST_LIVENESS_TTL_SECONDS)

    @staticmethod
    def request_key(request_id: str, tenant_name: str | None) -> str:
        tenant = tenant_name or _REDIS_GLOBAL_TENANT
        return f"{_REDIS_REQUEST_PREFIX}{tenant}:{request_id}"

    @staticmethod
    def response_key(request_id: str, tenant_name: str | None) -> str:
        tenant = tenant_name or _REDIS_GLOBAL_TENANT
        return f"{_REDIS_RESPONSE_PREFIX}{tenant}:{request_id}"

    @staticmethod
    def decode_response(request_id: str, raw_response: str | bytes) -> ApprovalResponse:
        response = ApprovalResponse.model_validate_json(raw_response, strict=True)
        if response.request_id != request_id:
            raise ValueError(
                f"Mirrored approval response request_id {response.request_id!r} does not match {request_id!r}"
            )
        if response.status not in _REMOTE_RESPONSE_STATUSES:
            raise ValueError(f"Unsupported mirrored approval response status for {request_id}: {response.status}")
        return response

    async def store_request(
        self,
        request: ApprovalRequest,
        *,
        ttl_seconds: int,
        tenant_name: str | None = None,
    ) -> bool:
        redis = await self.get_redis()
        if redis is None:
            return False
        request_tenant = tenant_name if tenant_name is not None else self.owner._request_tenant(request.id)
        try:
            await redis.setex(
                self.request_key(request.id, request_tenant),
                ttl_seconds,
                request.model_dump_json(),
            )
            return True
        except Exception as exc:  # noqa: BLE001 - registration decides whether a missing mirror is fatal
            logger.warning(
                "Failed to persist approval request to Redis",
                event="approval.redis.request_persist_failed",
                data={"request_id": request.id, **exception_log_data(exc)},
                exc_info=True,
            )
            return False

    async def read_response(
        self,
        request_id: str,
        *,
        tenant_name: str | None = None,
    ) -> tuple[ApprovalResponse | None, bool]:
        try:
            redis = await self.get_redis()
        except Exception as exc:  # noqa: BLE001 - durable state can still settle the local waiter
            logger.warning(
                "Failed to access Redis response for approval",
                event="approval.redis.response_access_failed",
                data={"request_id": request_id, **exception_log_data(exc)},
                exc_info=True,
            )
            return None, False
        if redis is None:
            return None, False
        request_tenant = tenant_name if tenant_name is not None else self.owner._request_tenant(request_id)
        try:
            raw_response = await redis.get(self.response_key(request_id, request_tenant))
        except Exception as exc:  # noqa: BLE001 - durable state can still settle the local waiter
            logger.warning(
                "Failed to peek Redis response for approval",
                event="approval.redis.response_peek_failed",
                data={"request_id": request_id, **exception_log_data(exc)},
                exc_info=True,
            )
            return None, False
        if not raw_response:
            return None, True
        return self.decode_response(request_id, raw_response), True

    async def read_responses(
        self,
        requests: list[ApprovalRequest],
    ) -> tuple[dict[str, str | bytes], str | None]:
        try:
            redis = await self.get_redis()
        except Exception as exc:  # noqa: BLE001 - caller backs off and checks durable state
            logger.warning(
                "Failed to access Redis for approval responses",
                event="approval.redis.response_read_access_failed",
                exc_info=True,
            )
            return {}, str(exc)
        if redis is None:
            return {}, "Redis is unavailable"

        keys = [self.response_key(request.id, self.owner._request_tenant(request.id)) for request in requests]
        try:
            values = await redis.mget(keys)
            if len(values) != len(requests):
                raise ValueError(f"Redis returned {len(values)} approval responses for {len(requests)} keys")
        except Exception as exc:  # noqa: BLE001 - caller backs off and checks durable state
            logger.warning(
                "Failed to read Redis approval responses",
                event="approval.redis.response_read_failed",
                data={"request_count": len(requests)},
                exc_info=True,
            )
            return {}, str(exc)
        return {
            request.id: raw_response for request, raw_response in zip(requests, values, strict=True) if raw_response
        }, None

    async def request_existence_batch(
        self,
        requests: list[ApprovalRequest],
    ) -> dict[str, bool | None]:
        if not requests:
            return {}
        try:
            redis = await self.get_redis()
        except Exception as exc:  # noqa: BLE001 - unavailable liveness must fail closed
            logger.warning(
                "Failed to access Redis approval leases",
                event="approval.redis.lease_access_failed",
                data={"request_count": len(requests), **exception_log_data(exc)},
                exc_info=True,
            )
            return {request.id: None for request in requests}
        if redis is None:
            value = None if self.coordination_required() else False
            return {request.id: value for request in requests}

        try:
            pipeline = redis.pipeline(transaction=False)
            for request in requests:
                pipeline.exists(self.request_key(request.id, self.owner._request_tenant(request.id)))
            results = await pipeline.execute()
            if len(results) != len(requests):
                raise ValueError(f"Redis returned {len(results)} approval leases for {len(requests)} requests")
        except Exception as exc:  # noqa: BLE001 - unavailable liveness must fail closed
            logger.warning(
                "Failed checking Redis approval request leases",
                event="approval.redis.lease_check_failed",
                data={"request_count": len(requests), **exception_log_data(exc)},
                exc_info=True,
            )
            return {request.id: None for request in requests}
        return {request.id: bool(exists) for request, exists in zip(requests, results, strict=True)}

    async def heartbeat_liveness_batch(
        self,
        requests: list[ApprovalRequest],
    ) -> dict[str, _LeaseHeartbeatStatus | None]:
        if not requests:
            return {}
        try:
            redis = await self.get_redis()
        except Exception as exc:  # noqa: BLE001 - durable state can still settle local waiters
            logger.warning(
                "Failed to access Redis approval leases",
                event="approval.redis.lease_access_failed",
                data={"request_count": len(requests), **exception_log_data(exc)},
                exc_info=True,
            )
            return {request.id: None for request in requests}
        if redis is None:
            return {request.id: None for request in requests}

        try:
            pipeline = redis.pipeline(transaction=False)
            for request in requests:
                await get_redis_script(redis, _HEARTBEAT_OWNED_LEASE_SCRIPT)(
                    keys=[self.request_key(request.id, self.owner._request_tenant(request.id))],
                    args=[request.model_dump_json(), _REDIS_REQUEST_LIVENESS_TTL_SECONDS],
                    client=pipeline,
                )
            results = await pipeline.execute()
            if len(results) != len(requests):
                raise ValueError(f"Redis refreshed {len(results)} approval leases for {len(requests)} requests")
        except Exception as exc:  # noqa: BLE001 - Redis failure is distinct from confirmed lease absence
            logger.warning(
                "Failed to refresh approval request leases",
                event="approval.redis.lease_refresh_failed",
                data={"request_count": len(requests), **exception_log_data(exc)},
                exc_info=True,
            )
            return {request.id: None for request in requests}
        try:
            statuses = [_LeaseHeartbeatStatus(result) for result in results]
        except (TypeError, ValueError):
            logger.error(
                f"Redis returned invalid approval lease heartbeat results: {results!r}",
                exc_info=True,
                event="approval.redis.lease_heartbeat_invalid",
            )
            return {request.id: None for request in requests}
        return {request.id: status for request, status in zip(requests, statuses, strict=True)}

    async def claim_missing_for_orphan_batch(
        self,
        requests: list[ApprovalRequest],
    ) -> dict[str, bool | None]:
        if not requests:
            return {}
        try:
            redis = await self.get_redis()
        except Exception as exc:  # noqa: BLE001 - unavailable liveness must fail closed
            logger.warning(
                "Failed to access Redis approval leases",
                event="approval.redis.lease_access_failed",
                data={"request_count": len(requests), **exception_log_data(exc)},
                exc_info=True,
            )
            return {request.id: None for request in requests}
        if redis is None:
            claimed = None if self.coordination_required() else True
            return {request.id: claimed for request in requests}

        try:
            pipeline = redis.pipeline(transaction=False)
            for request in requests:
                pipeline.set(
                    self.request_key(request.id, self.owner._request_tenant(request.id)),
                    _REDIS_ORPHAN_CLAIM,
                    ex=_REDIS_REQUEST_LIVENESS_TTL_SECONDS,
                    nx=True,
                )
            results = await pipeline.execute()
            if len(results) != len(requests):
                raise ValueError(f"Redis claimed {len(results)} approval leases for {len(requests)} requests")
        except Exception as exc:  # noqa: BLE001 - unavailable liveness must fail closed
            logger.warning(
                "Failed to claim orphaned approval requests",
                event="approval.redis.orphan_claim_failed",
                data={"request_count": len(requests), **exception_log_data(exc)},
                exc_info=True,
            )
            return {request.id: None for request in requests}
        return {request.id: bool(claimed) for request, claimed in zip(requests, results, strict=True)}

    async def peek_response(self, request_id: str, *, tenant_name: str | None = None) -> ApprovalResponse | None:
        response, _redis_available = await self.read_response(request_id, tenant_name=tenant_name)
        return response

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run())

    async def stop_if_idle(self) -> None:
        task = self.task
        if (
            task is not None
            and task is not asyncio.current_task()
            and not task.done()
            and not any(not future.done() for future in self.owner.response_futures.values())
        ):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if self.task is task:
                self.task = None
            if any(not future.done() for future in self.owner.response_futures.values()):
                self.start()

    async def run(self) -> None:
        restart_after_handoff = False
        try:
            await self._poll()
            restart_after_handoff = True
        finally:
            current_task = asyncio.current_task()
            if self.task is current_task:
                self.task = None
                if restart_after_handoff and any(not future.done() for future in self.owner.response_futures.values()):
                    self.start()

    @contextlib.asynccontextmanager
    async def _request_context(self, request_id: str) -> AsyncIterator[None]:
        # The poller serves multiple tenants; its creating task's request identity is unrelated.
        tenant = self.owner._request_tenant(request_id)
        if tenant is None:
            tenant = require_resolved_tenant_name()
        async with tenant_context(tenant):
            with service_principal_context(tenant):
                yield

    async def _poll(self) -> None:
        next_heartbeat = time.monotonic() + REDIS_REQUEST_HEARTBEAT_SECONDS
        redis_retry_seconds = min(settings.APPROVAL_REDIS_POLL_INTERVAL_SECONDS, _REDIS_RETRY_MAX_SECONDS)
        response_retry_after: dict[str, float] = {}
        response_retry_seconds: dict[str, float] = {}
        while True:
            requests = [
                request
                for request_id, request in self.owner.pending_requests.items()
                if (future := self.owner.response_futures.get(request_id)) is not None and not future.done()
            ]
            if not requests:
                return

            live_request_ids = {request.id for request in requests}
            self.unconfirmed_lease_restore_ids.intersection_update(live_request_ids)
            response_retry_after = {
                request_id: retry_at
                for request_id, retry_at in response_retry_after.items()
                if request_id in live_request_ids
            }
            response_retry_seconds = {
                request_id: retry_seconds
                for request_id, retry_seconds in response_retry_seconds.items()
                if request_id in live_request_ids
            }

            raw_responses, redis_error = await self.read_responses(requests)
            redis_available = redis_error is None
            if redis_available:
                redis_retry_seconds = min(settings.APPROVAL_REDIS_POLL_INTERVAL_SECONDS, _REDIS_RETRY_MAX_SECONDS)
            else:
                logger.warning(
                    f"Redis approval response polling unavailable; retrying in {redis_retry_seconds:.1f}s: "
                    f"{redis_error}",
                    event="approval.redis.poll_unavailable",
                )

            now = time.monotonic()
            for request in requests:
                raw_response = raw_responses.get(request.id)
                if raw_response is None or response_retry_after.get(request.id, 0) > now:
                    continue
                try:
                    response = self.decode_response(request.id, raw_response)
                except (TypeError, ValueError):
                    logger.error(
                        f"Malformed mirrored approval response for {request.id}",
                        exc_info=True,
                        event="approval.redis.response_malformed",
                    )
                    async with self._request_context(request.id):
                        await self.owner._settle_orphaned_waiter(
                            request,
                            reason="Malformed mirrored approval response.",
                        )
                    continue
                try:
                    async with self._request_context(request.id):
                        await self.owner._resolve_request(request, response)
                    response_retry_after.pop(request.id, None)
                    response_retry_seconds.pop(request.id, None)
                except Exception:  # noqa: BLE001 - retry or converge from the durable winner
                    async with self._request_context(request.id):
                        settled = request.conversation_id and await self.owner._settle_waiter_from_durable_terminal(
                            request.id
                        )
                    if settled:
                        response_retry_after.pop(request.id, None)
                        response_retry_seconds.pop(request.id, None)
                        continue
                    retry_seconds = min(
                        response_retry_seconds.get(request.id, settings.APPROVAL_REDIS_POLL_INTERVAL_SECONDS) * 2,
                        _REDIS_RETRY_MAX_SECONDS,
                    )
                    response_retry_seconds[request.id] = retry_seconds
                    response_retry_after[request.id] = time.monotonic() + retry_seconds
                    logger.error(
                        f"Failed resolving Redis approval response for {request.id}; retrying in {retry_seconds:.1f}s",
                        exc_info=True,
                        event="approval.redis.response_resolve_failed",
                    )

            if time.monotonic() >= next_heartbeat:
                untimed_requests = [
                    request
                    for request in requests
                    if request.timeout_seconds is None
                    and (future := self.owner.response_futures.get(request.id)) is not None
                    and not future.done()
                ]
                if untimed_requests:
                    lease_statuses = (
                        await self.heartbeat_liveness_batch(untimed_requests)
                        if redis_available
                        else {request.id: None for request in untimed_requests}
                    )
                    for request in untimed_requests:
                        if request.conversation_id and lease_statuses[request.id] == _LeaseHeartbeatStatus.RESTORED:
                            self.unconfirmed_lease_restore_ids.add(request.id)

                    for request in untimed_requests:
                        lease_status = lease_statuses[request.id]
                        needs_durable_reconciliation = (
                            lease_status is None
                            or lease_status == _LeaseHeartbeatStatus.BLOCKED
                            or lease_status == _LeaseHeartbeatStatus.RESTORED
                            or request.id in self.unconfirmed_lease_restore_ids
                        )
                        if not request.conversation_id or not needs_durable_reconciliation:
                            continue
                        async with self._request_context(request.id):
                            durable_terminal = await self.owner._settle_waiter_from_durable_terminal(request.id)
                        if durable_terminal is False and request.id in self.unconfirmed_lease_restore_ids:
                            self.unconfirmed_lease_restore_ids.discard(request.id)
                next_heartbeat = time.monotonic() + REDIS_REQUEST_HEARTBEAT_SECONDS

            await asyncio.sleep(
                settings.APPROVAL_REDIS_POLL_INTERVAL_SECONDS if redis_available else redis_retry_seconds
            )
            if not redis_available:
                redis_retry_seconds = min(redis_retry_seconds * 2, _REDIS_RETRY_MAX_SECONDS)

    async def respond(
        self,
        *,
        request: ApprovalRequest,
        status: ApprovalStatus,
        approver_id: str,
        reason: str | None,
        modified_arguments: JsonObject | None,
    ) -> RemoteApprovalOutcome:
        redis = await self.get_redis()
        if redis is None:
            if self.coordination_required():
                logger.warning(
                    f"Approval response miss for {request.id}: no local pending request and Redis is unavailable "
                    "for cross-worker approval responses.",
                    event="approval.response.redis_unavailable",
                )
            return RemoteApprovalOutcome.UNAVAILABLE

        request_tenant = self.owner._request_tenant(request.id)
        request_key = self.request_key(request.id, request_tenant)
        response_key = self.response_key(request.id, request_tenant)
        response = ApprovalResponse(
            request_id=request.id,
            status=status,
            approver=approver_id,
            reason=reason,
            modified_arguments=modified_arguments if status == ApprovalStatus.APPROVED else None,
            escalated=request.escalated,
        )
        try:
            result = await get_redis_script(redis, _RESPOND_TO_OWNED_REQUEST_SCRIPT)(
                keys=[request_key, response_key],
                args=[
                    _REDIS_ORPHAN_CLAIM,
                    response.model_dump_json(),
                    self.ttl_seconds(request.timeout_seconds, False),
                ],
            )
        except Exception as exc:  # noqa: BLE001 - caller must not see false success
            logger.warning(
                "Failed to persist Redis approval response",
                event="approval.redis.response_persist_failed",
                data={"request_id": request.id, **exception_log_data(exc)},
                exc_info=True,
            )
            return RemoteApprovalOutcome.UNAVAILABLE
        outcome = RemoteApprovalOutcome(result)
        if outcome == RemoteApprovalOutcome.ACCEPTED:
            logger.info(f"Approval {request.id} {status.value} by {approver_id} via Redis")
        elif outcome == RemoteApprovalOutcome.ALREADY_DECIDED:
            logger.info(f"Approval {request.id} already has a mirrored terminal decision")
        else:
            logger.info(f"Approval response for {request.id} found no live owner lease")
        return outcome

    async def delete_state(self, request_id: str, *, tenant_name: str | None = None) -> None:
        redis = await self.get_redis()
        if redis is None:
            return
        request_tenant = tenant_name if tenant_name is not None else self.owner._request_tenant(request_id)
        try:
            await redis.delete(
                self.request_key(request_id, request_tenant),
                self.response_key(request_id, request_tenant),
            )
        except Exception as exc:  # noqa: BLE001 - cleanup is best effort
            logger.debug(
                "Failed to delete Redis approval state",
                event="approval.redis.state_delete_failed",
                data={"request_id": request_id, **exception_log_data(exc)},
                exc_info=True,
            )
