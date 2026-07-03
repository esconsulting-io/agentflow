"""
Approval manager for user approval workflows in tool calling.
"""

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from functools import cache
import json
import os
import time
from typing import Any

from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import (
    ApprovalConfig,
    ApprovalDeniedError,
    ApprovalInvalidStatusError,
    ApprovalNotFoundError,
    ApprovalOrphanedError,
    ApprovalPermissionError,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalStats,
    ApprovalStatus,
    ApprovalTimeoutError,
)
from framework.services.artifact_service import APPROVAL_ARTIFACT_TYPE, ArtifactService
from framework.utils.redis_pool import get_shared_redis

logger = get_logger()

_REDIS_REQUEST_PREFIX = "agentflow:approval:request:"
_REDIS_RESPONSE_PREFIX = "agentflow:approval:response:"
_REDIS_GLOBAL_TENANT = "_global"
_REDIS_POLL_INTERVAL_SECONDS = float(os.getenv("APPROVAL_REDIS_POLL_INTERVAL_SECONDS", "0.5"))
_REMOTE_RESPONSE_ACK_TIMEOUT_SECONDS = float(os.getenv("APPROVAL_REMOTE_RESPONSE_ACK_TIMEOUT_SECONDS", "3.0"))
_REMOTE_RESPONSE_ACK_POLL_SECONDS = 0.1
_HUMAN_DECISION_STATUSES = frozenset({ApprovalStatus.APPROVED, ApprovalStatus.DENIED})
_REMOTE_RESPONSE_STATUSES = frozenset(
    {
        ApprovalStatus.APPROVED,
        ApprovalStatus.DENIED,
        ApprovalStatus.CANCELLED,
    }
)
_BACKEND_TERMINAL_STATUSES = frozenset(
    {
        ApprovalStatus.TIMEOUT,
        ApprovalStatus.CANCELLED,
        ApprovalStatus.ORPHANED,
    }
)


def _increment_status_count(stats: ApprovalStats, status: ApprovalStatus) -> None:
    if status == ApprovalStatus.APPROVED:
        stats.approved_count += 1
    elif status == ApprovalStatus.DENIED:
        stats.denied_count += 1
    elif status == ApprovalStatus.TIMEOUT:
        stats.timeout_count += 1
    elif status == ApprovalStatus.CANCELLED:
        stats.cancelled_count += 1
    elif status == ApprovalStatus.ORPHANED:
        stats.orphaned_count += 1


def _response_time_seconds_from_state(state: Any) -> float | None:
    if not isinstance(state, dict):
        return None
    value = state.get("response_time_seconds")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    response_time = float(value)
    return response_time if response_time >= 0 else None


class ApprovalManager:
    """Approval manager for tool calling workflows."""

    def __init__(self, db_session=None):
        self.db = db_session
        self.pending_requests: dict[str, ApprovalRequest] = {}
        self.response_futures: dict[str, asyncio.Future] = {}
        self.timeout_tasks: dict[str, asyncio.Task] = {}
        self.redis_tasks: dict[str, asyncio.Task] = {}
        self.escalation_events: dict[str, asyncio.Event] = {}
        self.request_tenants: dict[str, str | None] = {}
        self.resolving_requests: set[str] = set()
        self.approval_stats: dict[str, ApprovalStats] = {}
        self._stats_lock = asyncio.Lock()
        self.default_config = ApprovalConfig()
        logger.debug("ApprovalManager initialized")

    async def register_pending_request(
        self,
        request: ApprovalRequest,
        config: ApprovalConfig | None = None,
    ) -> asyncio.Future:
        """Register a request as pending and return the future the caller should await."""
        if not request.user_id:
            raise ValueError("Approval requests require user_id")
        config = config or self.default_config
        await self._ensure_persisted_request(request)
        self.pending_requests[request.id] = request
        self.request_tenants[request.id] = get_current_tenant()

        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self.response_futures[request.id] = future
        self.escalation_events[request.id] = asyncio.Event()
        redis_ttl_seconds = self._redis_ttl_seconds(request.timeout_seconds, config.escalate_on_timeout)
        await self._store_request_in_redis(request, ttl_seconds=redis_ttl_seconds)
        self.timeout_tasks[request.id] = asyncio.create_task(
            self._handle_request_timeout(
                request.id,
                request.timeout_seconds,
                config.escalate_on_timeout,
            )
        )
        self.redis_tasks[request.id] = asyncio.create_task(self._poll_redis_response(request))
        return future

    async def request_approval(
        self, request: ApprovalRequest, config: ApprovalConfig | None = None
    ) -> ApprovalResponse:
        """Request approval for a tool call and wait for response.

        This is a convenience wrapper for tests and direct service callers. The
        runtime tool path uses ``register_pending_request`` so it can stream the
        APPROVAL_REQUIRED event before awaiting the same future.
        """
        if not request.user_id:
            raise ValueError("Approval requests require user_id")
        start_time = time.monotonic()
        config = config or self.default_config

        if request.is_expired():
            response = ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.TIMEOUT,
                approver="system",
                reason=f"Request timed out after {request.timeout_seconds} seconds",
                response_time_seconds=time.monotonic() - start_time,
            )
            await self._persist_response_state(request, response)
            await self._update_statistics(request, response, time.monotonic() - start_time)
            raise ApprovalTimeoutError(request.id, request.timeout_seconds)

        future = await self.register_pending_request(request, config)

        try:
            response = await future
            response_time = time.monotonic() - start_time
            response.response_time_seconds = response_time

            if response.status == ApprovalStatus.DENIED:
                raise ApprovalDeniedError(request.id, response.approver, response.reason)
            elif response.status == ApprovalStatus.TIMEOUT:
                raise ApprovalTimeoutError(request.id, request.timeout_seconds)
            elif response.status == ApprovalStatus.ORPHANED:
                raise ApprovalOrphanedError(request.id)

            return response

        except asyncio.CancelledError:
            response = ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.CANCELLED,
                approver="system",
                reason="Request was cancelled",
                response_time_seconds=time.monotonic() - start_time,
            )
            await self._persist_response_state(request, response)
            await self._update_statistics(request, response, response.response_time_seconds or 0.0)
            raise

        finally:
            # Always cleanup resources
            await self._cleanup_request(request.id)

    async def respond_to_approval(
        self,
        request_id: str,
        status: ApprovalStatus | str,
        approver_id: str,
        reason: str | None = None,
        modified_arguments: dict[str, Any] | None = None,
    ) -> bool:
        """Respond to an approval request."""
        try:
            status = ApprovalStatus(status)
        except ValueError:
            raise ApprovalInvalidStatusError(status) from None
        if status not in _HUMAN_DECISION_STATUSES:
            raise ApprovalInvalidStatusError(status)

        request = self.pending_requests.get(request_id)
        future = self.response_futures.get(request_id)
        if request is not None and not self._request_matches_current_tenant(request_id):
            request = None
            future = None
        if request is None or future is None:
            request = await ArtifactService.get_approval_request(request_id)
            if not request:
                raise ApprovalNotFoundError(request_id)
            return await self._resolve_persisted_request_without_local_waiter(
                request=request,
                status=status,
                actor_id=approver_id,
                reason=reason,
                modified_arguments=modified_arguments,
                action_label="response",
            )

        if not request:
            raise ApprovalNotFoundError(request_id)
        if approver_id != request.user_id:
            raise ApprovalPermissionError(approver_id, request_id)
        if request.status != ApprovalStatus.PENDING:
            return False
        if future.done():
            await self._cleanup_request(request_id)
            return False
        if request.is_expired():
            await self._resolve_request(
                request,
                ApprovalResponse(
                    request_id=request.id,
                    status=ApprovalStatus.TIMEOUT,
                    approver="system",
                    reason=f"Request timed out after {request.timeout_seconds} seconds",
                ),
            )
            return False

        response = ApprovalResponse(
            request_id=request_id,
            status=status,
            approver=approver_id,
            reason=reason,
            modified_arguments=modified_arguments if status == ApprovalStatus.APPROVED else None,
        )
        await self._resolve_request(request, response)
        logger.info(f"Approval {request_id} {status.value} by {approver_id}")
        return True

    async def get_approval_request(self, request_id: str) -> ApprovalRequest | None:
        """Get an approval request from durable storage, falling back to local memory."""
        in_memory = self.pending_requests.get(request_id)
        if in_memory is not None and self._request_matches_current_tenant(request_id):
            return in_memory
        persisted = await ArtifactService.get_approval_request(request_id)
        if persisted is not None:
            return persisted
        return None

    async def get_pending_approvals(
        self, approver_id: str | None = None, include_expired: bool = False
    ) -> list[ApprovalRequest]:
        """Get pending approval requests, optionally filtered by approver."""
        requests_by_id: dict[str, ApprovalRequest] = {
            request_id: request
            for request_id, request in self.pending_requests.items()
            if self._request_matches_current_tenant(request_id)
        }
        for req in await ArtifactService.list_approval_requests():
            requests_by_id[req.id] = req

        pending: list[ApprovalRequest] = []
        for req in requests_by_id.values():
            if req.status != ApprovalStatus.PENDING:
                continue
            if not include_expired and req.is_expired():
                continue
            if approver_id and req.user_id != approver_id:
                continue
            pending.append(req)
        return sorted(pending, key=lambda r: (r.escalated, r.timestamp), reverse=True)

    async def cancel_approval(
        self, request_id: str, reason: str = "Cancelled by user", canceller_id: str = "system"
    ) -> bool:
        """Cancel a pending approval request."""
        request = self.pending_requests.get(request_id)
        future = self.response_futures.get(request_id)
        if request is not None and not self._request_matches_current_tenant(request_id):
            request = None
            future = None
        if request is None or future is None:
            request = await ArtifactService.get_approval_request(request_id)
            if not request:
                return False
            return await self._resolve_persisted_request_without_local_waiter(
                request=request,
                status=ApprovalStatus.CANCELLED,
                actor_id=canceller_id,
                reason=reason,
                modified_arguments=None,
                action_label="cancellation",
            )

        if canceller_id != request.user_id:
            raise ApprovalPermissionError(canceller_id, request_id)
        if request.status != ApprovalStatus.PENDING:
            return False
        if future.done():
            await self._cleanup_request(request_id)
            return False
        if request.is_expired():
            await self._resolve_request(
                request,
                ApprovalResponse(
                    request_id=request.id,
                    status=ApprovalStatus.TIMEOUT,
                    approver="system",
                    reason=f"Request timed out after {request.timeout_seconds} seconds",
                ),
            )
            return False
        await self._resolve_request(
            request,
            ApprovalResponse(
                request_id=request_id,
                status=ApprovalStatus.CANCELLED,
                approver=canceller_id,
                reason=reason,
            ),
        )
        logger.info(f"Approval {request_id} cancelled by {canceller_id}")
        return True

    async def get_approval_statistics(self, tool_id: str) -> ApprovalStats | None:
        """Get approval statistics for a specific tool."""
        return (await self.get_all_statistics()).get(tool_id)

    async def get_all_statistics(self) -> dict[str, ApprovalStats]:
        """Get approval statistics for all tools."""
        try:
            approval_artifacts = await ArtifactService.get_artifacts_by_type(APPROVAL_ARTIFACT_TYPE)
        except (ConnectionError, TimeoutError, ValueError, RuntimeError, OSError):
            logger.warning("Failed to derive approval statistics from durable artifacts", exc_info=True)
            return self.approval_stats.copy()
        if not approval_artifacts:
            return self.approval_stats.copy()
        stats_by_tool: dict[str, ApprovalStats] = {}
        response_time_sums: dict[str, float] = {}
        response_time_counts: dict[str, int] = {}
        try:
            persisted_requests = [
                (ArtifactService.approval_request_from_artifact(artifact), artifact.state)
                for artifact in approval_artifacts
            ]
        except (KeyError, TypeError, ValueError):
            logger.warning("Failed to derive approval statistics from malformed approval artifacts", exc_info=True)
            return self.approval_stats.copy()
        for request, state in persisted_requests:
            stats = stats_by_tool.get(request.tool_id)
            if stats is None:
                stats = ApprovalStats(
                    tool_id=request.tool_id,
                    tool_name=request.tool_name,
                    first_request=request.timestamp,
                )
                stats_by_tool[request.tool_id] = stats
            stats.total_requests += 1
            if stats.first_request is None or request.timestamp < stats.first_request:
                stats.first_request = request.timestamp
            if stats.last_request is None or request.timestamp > stats.last_request:
                stats.last_request = request.timestamp
            _increment_status_count(stats, request.status)
            response_time = _response_time_seconds_from_state(state)
            if response_time is not None:
                response_time_sums[request.tool_id] = response_time_sums.get(request.tool_id, 0.0) + response_time
                response_time_counts[request.tool_id] = response_time_counts.get(request.tool_id, 0) + 1
            stats.success_rate = stats.calculate_success_rate()
        for tool_id, stats in stats_by_tool.items():
            response_time_count = response_time_counts.get(tool_id, 0)
            if response_time_count:
                stats.avg_response_time = response_time_sums[tool_id] / response_time_count
        return stats_by_tool

    async def cleanup_expired_requests(self) -> int:
        """Clean up expired approval requests; returns the number cleaned up."""
        expired_requests = [
            request for request in await self.get_pending_approvals(include_expired=True) if request.is_expired()
        ]
        for request in expired_requests:
            await self._resolve_request(
                request,
                ApprovalResponse(
                    request_id=request.id,
                    status=ApprovalStatus.TIMEOUT,
                    approver="system",
                    reason=f"Request timed out after {request.timeout_seconds} seconds",
                ),
            )
        cleaned_up = len(expired_requests)
        if cleaned_up:
            logger.info(f"Cleaned up {cleaned_up} expired requests")
        return cleaned_up

    async def cleanup_orphaned_requests(self) -> int:
        """Mark persisted pending approvals orphaned when no live waiter can own them.

        In multi-worker deployments Redis is the only cross-worker ownership
        signal we have. Without Redis, each worker can only fail closed at
        response time; a periodic orphan sweep would incorrectly kill requests
        owned by sibling workers.
        """
        if _configured_worker_count() > 1:
            return 0
        orphaned = 0
        for request in await self.get_pending_approvals(include_expired=False):
            if request.id in self.response_futures:
                continue
            redis_request_exists = await self._redis_request_exists(request.id)
            if redis_request_exists is None:
                logger.warning(f"Skipping orphan cleanup for approval {request.id}: Redis liveness check unavailable")
                continue
            if redis_request_exists:
                continue
            await self._mark_request_orphaned(request)
            orphaned += 1
        if orphaned:
            logger.warning(f"Marked {orphaned} orphaned approval request(s)")
        return orphaned

    async def _handle_request_timeout(
        self,
        request_id: str,
        timeout_seconds: int,
        escalate_on_timeout: bool = False,
    ):
        """Handle timeout for an approval request.

        Once the timeout has fired, the awaiting tool MUST observe a resolved
        future or it will hang forever. The body below can fail in many ways
        (DB blip during get_approval_request, escalate_timeout raising,
        Redis/db error inside _resolve_request) — the finally block is the
        guarantee that the future is set no matter what.
        """
        try:
            await asyncio.sleep(timeout_seconds)
        except asyncio.CancelledError:
            # Request was resolved normally before the timeout fired.
            return

        rearmed = False
        try:
            request = await self.get_approval_request(request_id)
            future = self.response_futures.get(request_id)
            if not request or request.status != ApprovalStatus.PENDING:
                return
            if future is None or future.done():
                return
            redis_response = await self._peek_redis_response(request_id)
            if redis_response is not None:
                await self._resolve_request(request, redis_response)
                logger.info(f"Approval {request_id} resolved via Redis at timeout boundary")
                return
            if escalate_on_timeout and not request.escalated:
                await self._escalate_request(request)
                rearmed = True
                self.timeout_tasks[request_id] = asyncio.create_task(
                    self._handle_request_timeout(
                        request_id,
                        timeout_seconds,
                        escalate_on_timeout,
                    )
                )
                logger.warning(f"Approval {request_id} escalated after timeout")
                return
            await self._resolve_request(
                request,
                ApprovalResponse(
                    request_id=request_id,
                    status=ApprovalStatus.TIMEOUT,
                    approver="system",
                    reason=f"Request timed out after {timeout_seconds} seconds",
                    escalated=request.escalated,
                ),
            )
            logger.warning(f"Approval {request_id} timed out")
        except Exception:
            logger.error(
                f"Approval timeout handler for {request_id} raised; future will be set in finally",
                exc_info=True,
            )
        finally:
            # Backstop: even if the body above raised before _resolve_request
            # completed, the awaiter must not hang. Set the future directly.
            future = self.response_futures.get(request_id)
            if not rearmed and future is not None and not future.done():
                future.set_result(
                    ApprovalResponse(
                        request_id=request_id,
                        status=ApprovalStatus.TIMEOUT,
                        approver="system",
                        reason=f"Request timed out after {timeout_seconds} seconds (handler failed)",
                    )
                )

    async def _escalate_request(self, request: ApprovalRequest) -> None:
        """Re-arm a pending request once after its first timeout window."""
        now = datetime.now(timezone.utc)
        request.escalated = True
        request.expires_at = now + timedelta(seconds=request.timeout_seconds)
        self.pending_requests[request.id] = request
        if request.conversation_id:
            await self._ensure_persisted_request(request)
            await ArtifactService.update_approval_artifact_state(
                request.id,
                {
                    "status": ApprovalStatus.PENDING.value,
                    "escalated": True,
                    "expires_at": request.expires_at.isoformat(),
                    "escalated_at": now.isoformat(),
                },
            )
        event = self.escalation_events.get(request.id)
        if event is not None:
            event.set()
        await self._store_request_in_redis(
            request,
            ttl_seconds=self._redis_ttl_seconds(request.timeout_seconds, escalate_on_timeout=True),
        )

    async def wait_for_escalation(self, request_id: str, future: asyncio.Future) -> bool:
        """Return when the request is escalated, or False if the approval resolves first."""
        event = self.escalation_events.get(request_id)
        if event is None:
            return False
        escalation_task = asyncio.create_task(event.wait())
        try:
            done, _ = await asyncio.wait({future, escalation_task}, return_when=asyncio.FIRST_COMPLETED)
            return escalation_task in done and event.is_set()
        finally:
            escalation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await escalation_task

    @staticmethod
    def _redis_ttl_seconds(timeout_seconds: int, escalate_on_timeout: bool) -> int:
        multiplier = 2 if escalate_on_timeout else 1
        return max(int(timeout_seconds) * multiplier + 60, 60)

    def _request_matches_current_tenant(self, request_id: str) -> bool:
        current_tenant = get_current_tenant()
        if current_tenant is None:
            return True
        return self.request_tenants.get(request_id) == current_tenant

    def _request_tenant(self, request_id: str) -> str | None:
        return self.request_tenants.get(request_id) or get_current_tenant()

    @staticmethod
    def _redis_request_key(request_id: str, tenant_name: str | None) -> str:
        tenant = tenant_name or _REDIS_GLOBAL_TENANT
        return f"{_REDIS_REQUEST_PREFIX}{tenant}:{request_id}"

    @staticmethod
    def _redis_response_key(request_id: str, tenant_name: str | None) -> str:
        tenant = tenant_name or _REDIS_GLOBAL_TENANT
        return f"{_REDIS_RESPONSE_PREFIX}{tenant}:{request_id}"

    async def _store_request_in_redis(
        self,
        request: ApprovalRequest,
        *,
        ttl_seconds: int,
        tenant_name: str | None = None,
    ):
        """Store approval request in Redis."""
        redis = await get_shared_redis()
        if redis is None:
            return
        request_tenant = tenant_name if tenant_name is not None else self._request_tenant(request.id)
        try:
            await redis.setex(
                self._redis_request_key(request.id, request_tenant),
                ttl_seconds,
                request.model_dump_json(),
            )
        except Exception as e:  # noqa: BLE001 - Redis is optional; local future remains authoritative
            logger.warning(f"Failed to persist approval request {request.id} to Redis: {e}")

    async def _peek_redis_response(self, request_id: str, *, tenant_name: str | None = None) -> ApprovalResponse | None:
        """Best-effort read of a mirrored cross-worker approval response."""
        redis = await get_shared_redis()
        if redis is None:
            return None
        request_tenant = tenant_name if tenant_name is not None else self._request_tenant(request_id)
        try:
            raw_response = await redis.get(self._redis_response_key(request_id, request_tenant))
        except Exception as e:  # noqa: BLE001 - Redis is optional; fall back to local state
            logger.warning(f"Failed to peek Redis response for approval {request_id}: {e}")
            return None
        if not raw_response:
            return None
        try:
            response = ApprovalResponse.model_validate(json.loads(raw_response))
        except Exception as e:  # noqa: BLE001 - bad mirrored payload should not break local timeout
            logger.warning(f"Discarding malformed Redis response for approval {request_id}: {e}")
            return None
        if response.status not in _REMOTE_RESPONSE_STATUSES:
            logger.warning(f"Discarding unsupported Redis response status for approval {request_id}: {response.status}")
            return None
        return response

    async def _poll_redis_response(self, request: ApprovalRequest) -> None:
        """Wake this worker when another process writes a mirrored approval response."""
        request_tenant = self._request_tenant(request.id)
        redis = await get_shared_redis()
        if redis is None:
            return

        future = self.response_futures.get(request.id)
        while future is not None and not future.done():
            response = await self._peek_redis_response(request.id, tenant_name=request_tenant)
            if response is not None:
                try:
                    await self._resolve_request(request, response)
                except Exception:
                    logger.error(f"Failed resolving Redis approval response for {request.id}", exc_info=True)
                return
            await asyncio.sleep(_REDIS_POLL_INTERVAL_SECONDS)
            future = self.response_futures.get(request.id)

    async def _resolve_persisted_request_without_local_waiter(
        self,
        *,
        request: ApprovalRequest,
        status: ApprovalStatus,
        actor_id: str,
        reason: str | None,
        modified_arguments: dict[str, Any] | None,
        action_label: str,
    ) -> bool:
        """Apply a decision to a request whose live future belongs to another process."""
        if actor_id != request.user_id:
            raise ApprovalPermissionError(actor_id, request.id)
        if request.status != ApprovalStatus.PENDING:
            return False
        if request.is_expired():
            await self._resolve_request(
                request,
                ApprovalResponse(
                    request_id=request.id,
                    status=ApprovalStatus.TIMEOUT,
                    approver="system",
                    reason=f"Request timed out after {request.timeout_seconds} seconds",
                ),
            )
            return False

        accepted_remotely = await self._respond_via_redis(
            request=request,
            status=status,
            approver_id=actor_id,
            reason=reason,
            modified_arguments=modified_arguments,
        )
        if accepted_remotely:
            if await self._wait_for_durable_decision_ack(request.id, status):
                return True
            logger.warning(
                f"Approval {action_label} for {request.id} was mirrored in Redis but no durable {status.value} "
                "state appeared; treating it as not applied."
            )
            if _configured_worker_count() <= 1:
                latest = await ArtifactService.get_approval_request(request.id)
                if latest and latest.status == ApprovalStatus.PENDING and not latest.is_expired():
                    await self._mark_request_orphaned(latest)
                    raise ApprovalOrphanedError(request.id)
            return False

        if _configured_worker_count() > 1:
            logger.warning(
                f"Approval {action_label} miss for {request.id}: no local waiter and no remote owner accepted it."
            )
            return False
        await self._mark_request_orphaned(request)
        raise ApprovalOrphanedError(request.id)

    async def _respond_via_redis(
        self,
        *,
        request: ApprovalRequest,
        status: ApprovalStatus,
        approver_id: str,
        reason: str | None,
        modified_arguments: dict[str, Any] | None,
    ) -> bool:
        """Persist a response for an approval owned by another worker, if mirrored in Redis."""
        redis = await get_shared_redis()
        if redis is None:
            if _configured_worker_count() > 1:
                logger.warning(
                    f"Approval response miss for {request.id}: no local pending request and Redis is unavailable "
                    "for cross-worker approval responses."
                )
            return False

        request_tenant = self._request_tenant(request.id)
        request_key = self._redis_request_key(request.id, request_tenant)
        response_key = self._redis_response_key(request.id, request_tenant)
        try:
            raw_request = await redis.get(request_key)
        except Exception as e:  # noqa: BLE001 - response endpoint should degrade to fail-closed 409/404
            logger.warning(f"Failed to load Redis approval request {request.id}: {e}")
            return False
        if not raw_request:
            if _configured_worker_count() > 1:
                logger.warning(
                    f"Approval response miss for {request.id}: no local pending request and no Redis mirror."
                )
            return False

        if request.user_id and approver_id != request.user_id:
            raise ApprovalPermissionError(approver_id, request.id)
        if request.status != ApprovalStatus.PENDING or request.is_expired():
            return False

        response = ApprovalResponse(
            request_id=request.id,
            status=status,
            approver=approver_id,
            reason=reason,
            modified_arguments=modified_arguments if status == ApprovalStatus.APPROVED else None,
        )
        try:
            ttl = await redis.ttl(request_key)
            ttl_seconds = int(ttl) if isinstance(ttl, int) and ttl > 0 else request.timeout_seconds
            await redis.setex(response_key, ttl_seconds, response.model_dump_json())
        except Exception as e:  # noqa: BLE001 - caller must not see false success
            logger.warning(f"Failed to persist Redis approval response {request.id}: {e}")
            return False
        logger.info(f"Approval {request.id} {status.value} by {approver_id} via Redis")
        return True

    async def _wait_for_durable_decision_ack(self, request_id: str, expected_status: ApprovalStatus) -> bool:
        """Wait briefly until the owning worker applies a Redis-delivered decision."""
        deadline = time.monotonic() + _REMOTE_RESPONSE_ACK_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            request = await ArtifactService.get_approval_request(request_id)
            if request is None:
                return False
            if request.status == expected_status:
                return True
            if request.status != ApprovalStatus.PENDING:
                return False
            await asyncio.sleep(_REMOTE_RESPONSE_ACK_POLL_SECONDS)
        return False

    async def _redis_request_exists(self, request_id: str) -> bool | None:
        """Return Redis mirror presence, or None when Redis should exist but cannot be checked."""
        redis = await get_shared_redis()
        if redis is None:
            return None if os.getenv("REDIS_URL") else False
        request_tenant = self._request_tenant(request_id)
        try:
            return bool(await redis.exists(self._redis_request_key(request_id, request_tenant)))
        except Exception as e:  # noqa: BLE001 - Redis is optional
            logger.warning(f"Failed checking Redis approval request {request_id}: {e}")
            return None

    async def _delete_redis_state(self, request_id: str, *, tenant_name: str | None = None) -> None:
        redis = await get_shared_redis()
        if redis is None:
            return
        request_tenant = tenant_name if tenant_name is not None else self._request_tenant(request_id)
        try:
            await redis.delete(
                self._redis_request_key(request_id, request_tenant),
                self._redis_response_key(request_id, request_tenant),
            )
        except Exception as e:  # noqa: BLE001 - cleanup is best effort
            logger.debug(f"Failed to delete Redis approval state {request_id}: {e}")

    async def _mark_request_orphaned(self, request: ApprovalRequest) -> None:
        response = ApprovalResponse(
            request_id=request.id,
            status=ApprovalStatus.ORPHANED,
            approver="system",
            reason="Original tool execution is no longer running; approval decision cannot be applied.",
        )
        await self._resolve_request(request, response)

    async def _update_statistics(self, request: ApprovalRequest, response: ApprovalResponse, response_time: float):
        """Update fallback in-process approval statistics for non-durable requests."""
        async with self._stats_lock:
            if request.tool_id not in self.approval_stats:
                self.approval_stats[request.tool_id] = ApprovalStats(
                    tool_id=request.tool_id,
                    tool_name=request.tool_name,
                    first_request=request.timestamp,
                )

            stats = self.approval_stats[request.tool_id]
            stats.total_requests += 1
            stats.last_request = request.timestamp

            _increment_status_count(stats, response.status)

            if response_time > 0:
                stats.avg_response_time = (
                    stats.avg_response_time * (stats.total_requests - 1) + response_time
                ) / stats.total_requests

            stats.success_rate = stats.calculate_success_rate()

    async def _ensure_persisted_request(self, request: ApprovalRequest):
        """Ensure a conversation-scoped approval has a durable artifact row."""
        if not request.conversation_id:
            return
        existing = await ArtifactService.get_approval_request(request.id)
        if existing is None:
            await ArtifactService.create_approval_artifact(request)

    async def _persist_response_state(self, request: ApprovalRequest, response: ApprovalResponse):
        """Persist the latest approval lifecycle state when the request is durable."""
        if not request.conversation_id:
            return
        await self._ensure_persisted_request(request)
        response_timestamp = response.timestamp
        if response_timestamp.tzinfo is None:
            response_timestamp = response_timestamp.replace(tzinfo=timezone.utc)
        response_timestamp_iso = response_timestamp.astimezone(timezone.utc).isoformat()
        state: dict[str, Any] = {
            "status": response.status.value,
            "approver": response.approver,
            "reason": response.reason,
            "modified_arguments": response.modified_arguments,
            "responded_at": response_timestamp_iso,
            "response_time_seconds": response.response_time_seconds,
            "escalated": response.escalated,
        }
        if response.status == ApprovalStatus.APPROVED:
            state["approved_at"] = response_timestamp_iso
        elif response.status == ApprovalStatus.DENIED:
            state["denied_at"] = response_timestamp_iso
        elif response.status == ApprovalStatus.TIMEOUT:
            state["timed_out_at"] = response_timestamp_iso
        elif response.status == ApprovalStatus.CANCELLED:
            state["cancelled_at"] = response_timestamp_iso
        elif response.status == ApprovalStatus.ORPHANED:
            state["orphaned_at"] = response_timestamp_iso
        await ArtifactService.update_approval_artifact_state(request.id, state)

    async def _resolve_request(self, request: ApprovalRequest, response: ApprovalResponse):
        """Persist the terminal state and resolve any live waiter.

        Guards against the race between timeout and user response:
        the first caller to mark the request as resolving persists before
        releasing the waiter, preventing tools from executing against a durable
        request that still appears pending.
        """
        future = self.response_futures.get(request.id)
        if future is not None and future.done():
            logger.info(f"Approval {request.id} already resolved, ignoring {response.status}")
            return
        if request.id in self.resolving_requests:
            logger.info(f"Approval {request.id} is already resolving, ignoring {response.status}")
            return
        self.resolving_requests.add(request.id)
        try:
            if future is None and response.status not in _BACKEND_TERMINAL_STATUSES:
                response = ApprovalResponse(
                    request_id=request.id,
                    status=ApprovalStatus.ORPHANED,
                    approver="system",
                    reason="Original tool execution is no longer running; approval decision cannot be applied.",
                )
            if response.response_time_seconds is None:
                response_time = (response.timestamp - request.timestamp).total_seconds()
                response.response_time_seconds = max(response_time, 0.0)
            await self._persist_response_state(request, response)
            await self._update_statistics(request, response, response.response_time_seconds or 0.0)
            future = self.response_futures.get(request.id)
            if future is None:
                await self._cleanup_request(request.id)
                return
            if future.done():
                logger.info(f"Approval {request.id} future resolved concurrently")
                return
            try:
                future.set_result(response)
            except asyncio.InvalidStateError:
                logger.info(f"Approval {request.id} future resolved concurrently")
                return
            return  # waiter's finally block handles cleanup
        finally:
            self.resolving_requests.discard(request.id)

    async def cleanup_request(self, request_id: str) -> None:
        """Public cleanup hook for a completed in-process approval waiter."""
        await self._cleanup_request(request_id)

    async def _cleanup_request(self, request_id: str):
        """Clean up resources for a completed request."""
        self.pending_requests.pop(request_id, None)
        self.response_futures.pop(request_id, None)
        request_tenant = self.request_tenants.pop(request_id, None)
        self.resolving_requests.discard(request_id)
        timeout_task = self.timeout_tasks.pop(request_id, None)
        if timeout_task and not timeout_task.done():
            timeout_task.cancel()
        redis_task = self.redis_tasks.pop(request_id, None)
        current_task = asyncio.current_task()
        if redis_task and redis_task is not current_task and not redis_task.done():
            redis_task.cancel()
        self.escalation_events.pop(request_id, None)
        await self._delete_redis_state(request_id, tenant_name=request_tenant)


def _configured_worker_count() -> int:
    """Best-effort worker count from common deployment env vars."""
    for key in ("UVICORN_WORKERS", "WEB_CONCURRENCY", "GUNICORN_WORKERS"):
        raw = os.getenv(key)
        if not raw:
            continue
        try:
            parsed = int(raw.strip())
        except ValueError:
            continue
        if parsed > 0:
            return parsed
    return 1


@cache
def get_approval_manager() -> ApprovalManager:
    """Return the process-wide approval manager.

    ``functools.cache`` keeps a single instance per process so the
    approval-future map (``response_futures``) is shared across callers.
    Tests can call ``get_approval_manager.cache_clear()`` for isolation.
    """
    return ApprovalManager()
