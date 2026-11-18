"""
Approval manager for user approval workflows in tool calling.
"""

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from functools import cache
import os
import time
from typing import Any

from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import (
    ApprovalDecisionOutcome,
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
from framework.services.approval_redis_coordination import ApprovalRedisCoordinator
from framework.services.artifact_service import APPROVAL_ARTIFACT_TYPE, ArtifactService
from framework.utils.redis_pool import get_shared_redis

logger = get_logger()

_HUMAN_DECISION_STATUSES = frozenset({ApprovalStatus.APPROVED, ApprovalStatus.DENIED})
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
        self.response_futures: dict[str, asyncio.Future[ApprovalResponse]] = {}
        self.timeout_tasks: dict[str, asyncio.Task] = {}
        self.redis_coordination = ApprovalRedisCoordinator(
            self,
            coordination_required=_distributed_approval_coordination_required,
            get_redis=lambda: get_shared_redis(),
        )
        self.escalation_events: dict[str, asyncio.Event] = {}
        self.request_tenants: dict[str, str | None] = {}
        self.resolving_requests: set[str] = set()
        self.approval_stats: dict[str, ApprovalStats] = {}
        self._stats_lock = asyncio.Lock()
        logger.debug("ApprovalManager initialized")

    async def register_pending_request(
        self,
        request: ApprovalRequest,
        *,
        escalate_on_timeout: bool = False,
    ) -> asyncio.Future[ApprovalResponse]:
        """Register a request as pending and return the future the caller should await."""
        if not request.user_id:
            raise ValueError("Approval requests require user_id")
        if type(escalate_on_timeout) is not bool:
            raise TypeError("escalate_on_timeout must be a boolean")
        if escalate_on_timeout and request.timeout_seconds is None:
            raise ValueError("escalate_on_timeout requires request.timeout_seconds")
        await self._ensure_persisted_request(request)
        self.pending_requests[request.id] = request
        self.request_tenants[request.id] = get_current_tenant()

        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalResponse] = loop.create_future()
        self.response_futures[request.id] = future
        self.escalation_events[request.id] = asyncio.Event()
        redis_ttl_seconds = self.redis_coordination.ttl_seconds(request.timeout_seconds, escalate_on_timeout)
        redis_stored = await self.redis_coordination.store_request(request, ttl_seconds=redis_ttl_seconds)
        if _distributed_approval_coordination_required() and not redis_stored:
            try:
                await self._mark_request_orphaned(request)
            finally:
                await self._cleanup_request(request.id)
            raise ApprovalOrphanedError(request.id)
        if request.timeout_seconds is not None:
            self.timeout_tasks[request.id] = asyncio.create_task(
                self._handle_request_timeout(
                    request.id,
                    request.timeout_seconds,
                    escalate_on_timeout,
                )
            )
        if redis_stored:
            self.redis_coordination.start()
        return future

    async def request_approval(
        self,
        request: ApprovalRequest,
        *,
        escalate_on_timeout: bool = False,
    ) -> ApprovalResponse:
        """Request approval for a tool call and wait for response.

        This is a convenience wrapper for tests and direct service callers. The
        runtime tool path uses ``register_pending_request`` so it can stream the
        APPROVAL_REQUIRED event before awaiting the same future.
        """
        if not request.user_id:
            raise ValueError("Approval requests require user_id")
        start_time = time.monotonic()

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

        future = await self.register_pending_request(
            request,
            escalate_on_timeout=escalate_on_timeout,
        )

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
    ) -> ApprovalDecisionOutcome:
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
            return ApprovalDecisionOutcome.REJECTED
        if future.done():
            await self._cleanup_request(request_id)
            return ApprovalDecisionOutcome.REJECTED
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
            return ApprovalDecisionOutcome.REJECTED

        response = ApprovalResponse(
            request_id=request_id,
            status=status,
            approver=approver_id,
            reason=reason,
            modified_arguments=modified_arguments if status == ApprovalStatus.APPROVED else None,
            escalated=request.escalated,
        )
        resolved = await self._resolve_request(request, response)
        if resolved is None or resolved.status != status:
            return ApprovalDecisionOutcome.REJECTED
        logger.info(f"Approval {request_id} {status.value} by {approver_id}")
        return ApprovalDecisionOutcome.APPLIED

    async def get_approval_request(self, request_id: str) -> ApprovalRequest | None:
        """Get an approval request from durable storage, falling back to local memory."""
        in_memory = self.pending_requests.get(request_id)
        if in_memory is not None and self._request_matches_current_tenant(request_id):
            return in_memory
        persisted = await ArtifactService.get_approval_request(request_id)
        if persisted is not None:
            return persisted
        return None

    async def _get_approval_requests(self, conversation_id: str | None = None) -> list[ApprovalRequest]:
        requests_by_id = {
            request_id: request
            for request_id, request in self.pending_requests.items()
            if self._request_matches_current_tenant(request_id)
            and (conversation_id is None or request.conversation_id == conversation_id)
        }
        for request in await ArtifactService.list_approval_requests(conversation_id=conversation_id):
            requests_by_id[request.id] = request
        return list(requests_by_id.values())

    async def get_pending_approvals(
        self,
        approver_id: str | None = None,
        include_expired: bool = False,
        *,
        conversation_id: str | None = None,
    ) -> list[ApprovalRequest]:
        """Get pending approval requests, optionally filtered by approver."""
        pending: list[ApprovalRequest] = []
        for req in await self._get_approval_requests(conversation_id):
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
    ) -> ApprovalDecisionOutcome:
        """Cancel a pending approval request."""
        request = self.pending_requests.get(request_id)
        future = self.response_futures.get(request_id)
        if request is not None and not self._request_matches_current_tenant(request_id):
            request = None
            future = None
        if request is None or future is None:
            request = await ArtifactService.get_approval_request(request_id)
            if not request:
                return ApprovalDecisionOutcome.REJECTED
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
            return ApprovalDecisionOutcome.REJECTED
        if future.done():
            await self._cleanup_request(request_id)
            return ApprovalDecisionOutcome.REJECTED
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
            return ApprovalDecisionOutcome.REJECTED
        resolved = await self._resolve_request(
            request,
            ApprovalResponse(
                request_id=request_id,
                status=ApprovalStatus.CANCELLED,
                approver=canceller_id,
                reason=reason,
            ),
        )
        if resolved is None or resolved.status != ApprovalStatus.CANCELLED:
            return ApprovalDecisionOutcome.REJECTED
        logger.info(f"Approval {request_id} cancelled by {canceller_id}")
        return ApprovalDecisionOutcome.APPLIED

    async def cancel_pending_approvals_for_calls(
        self,
        call_ids: set[str],
        *,
        conversation_id: str,
        canceller_id: str,
        reason: str,
    ) -> list[ApprovalRequest]:
        """Retire pending approvals owned by cancelled execution calls."""
        if not call_ids:
            return []

        cancelled: list[ApprovalRequest] = []
        for request in await self._get_approval_requests(conversation_id):
            if request.call_id not in call_ids:
                continue
            if request.status == ApprovalStatus.CANCELLED:
                cancelled.append(request)
                continue
            if request.status != ApprovalStatus.PENDING:
                continue
            response = ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.CANCELLED,
                approver=canceller_id,
                reason=reason,
            )
            try:
                future = self.response_futures.get(request.id)
                if future is not None:
                    resolved = await self._resolve_request(request, response)
                    if resolved is None:
                        try:
                            resolved = await asyncio.wait_for(asyncio.shield(future), timeout=1.0)
                        except TimeoutError:
                            resolved = await ArtifactService.get_approval_response(request.id)
                            if resolved is None:
                                raise RuntimeError(
                                    f"Approval {request.id} cancellation did not settle within one second"
                                ) from None
                else:
                    response.response_time_seconds = max(
                        (response.timestamp - request.timestamp).total_seconds(),
                        0.0,
                    )
                    if await self._persist_response_state(
                        request,
                        response,
                        request_already_persisted=True,
                    ):
                        await self._update_statistics(
                            request,
                            response,
                            response.response_time_seconds,
                        )
                        resolved = response
                    else:
                        resolved = await ArtifactService.get_approval_response(request.id)
                        if resolved is None:
                            raise RuntimeError(f"Approval {request.id} cancellation lost without a durable winner")
                    if resolved.status == ApprovalStatus.CANCELLED:
                        try:
                            await self.redis_coordination.respond(
                                request=request,
                                status=resolved.status,
                                approver_id=resolved.approver,
                                reason=resolved.reason,
                                modified_arguments=None,
                            )
                        except Exception:  # noqa: BLE001 - durable cancellation already succeeded
                            logger.warning(
                                f"Failed to notify the live owner that approval {request.id} was cancelled",
                                exc_info=True,
                            )
            except Exception:  # noqa: BLE001 - one approval failure must not strand sibling cancellations
                logger.warning(f"Failed to cancel approval {request.id} for execution {request.call_id}", exc_info=True)
                continue
            if resolved is not None and resolved.status == ApprovalStatus.CANCELLED:
                cancelled.append(request)
        return cancelled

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

    async def cleanup_resolved_markers(self) -> int:
        return await ArtifactService.resolve_terminal_approval_markers()

    async def cleanup_orphaned_requests(self) -> int:
        """Mark persisted pending approvals orphaned when no live waiter can own them.

        In multi-worker deployments Redis is the only cross-worker ownership
        signal we have. Orphan cleanup must atomically claim a missing lease
        after the liveness grace window; unavailable Redis remains fail-closed.
        """
        requests = [
            request
            for request in await self.get_pending_approvals(include_expired=False)
            if request.id not in self.response_futures
        ]
        request_existence = await self.redis_coordination.request_existence_batch(requests)
        orphan_candidates: list[ApprovalRequest] = []
        for request in requests:
            redis_request_exists = request_existence[request.id]
            if redis_request_exists is None:
                logger.warning(f"Skipping orphan cleanup for approval {request.id}: Redis liveness check unavailable")
                continue
            if redis_request_exists:
                continue
            if _distributed_approval_coordination_required() and not self.redis_coordination.lease_absence_can_orphan(
                request
            ):
                continue
            orphan_candidates.append(request)

        orphan_claims = await self.redis_coordination.claim_missing_for_orphan_batch(orphan_candidates)
        orphaned = 0
        for request in orphan_candidates:
            claimed = orphan_claims[request.id]
            if claimed is None:
                logger.warning(f"Skipping orphan cleanup for approval {request.id}: Redis orphan claim unavailable")
                continue
            if not claimed:
                continue
            if await self._mark_request_orphaned(request):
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
            redis_response = await self.redis_coordination.peek_response(request_id)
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
        if request.timeout_seconds is None:
            raise ValueError("Cannot escalate an approval request without a timeout")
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
        await self.redis_coordination.store_request(
            request,
            ttl_seconds=self.redis_coordination.ttl_seconds(request.timeout_seconds, escalate_on_timeout=True),
        )

    async def wait_for_escalation(
        self,
        request_id: str,
        future: asyncio.Future[ApprovalResponse],
    ) -> bool:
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

    def _request_matches_current_tenant(self, request_id: str) -> bool:
        current_tenant = get_current_tenant()
        if current_tenant is None:
            return True
        return self.request_tenants.get(request_id) == current_tenant

    def _request_tenant(self, request_id: str) -> str | None:
        return self.request_tenants.get(request_id) or get_current_tenant()

    async def _settle_waiter_from_durable_terminal(self, request_id: str) -> bool | None:
        """Return terminal, pending, or unavailable after reconciling durable state."""
        try:
            response = await ArtifactService.get_approval_response(request_id)
        except Exception:  # noqa: BLE001 - a transient durable read failure must leave the waiter pending
            logger.warning(f"Failed reading durable approval response for {request_id}", exc_info=True)
            return None
        if response is None:
            return False
        future = self.response_futures.get(request_id)
        if future is not None and not future.done():
            with contextlib.suppress(asyncio.InvalidStateError):
                future.set_result(response)
        return True

    async def _resolve_persisted_request_without_local_waiter(
        self,
        *,
        request: ApprovalRequest,
        status: ApprovalStatus,
        actor_id: str,
        reason: str | None,
        modified_arguments: dict[str, Any] | None,
        action_label: str,
    ) -> ApprovalDecisionOutcome:
        """Apply a decision to a request whose live future belongs to another process."""
        if actor_id != request.user_id:
            raise ApprovalPermissionError(actor_id, request.id)
        if request.status != ApprovalStatus.PENDING:
            return ApprovalDecisionOutcome.REJECTED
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
            return ApprovalDecisionOutcome.REJECTED

        remote_response = await self.redis_coordination.respond(
            request=request,
            status=status,
            approver_id=actor_id,
            reason=reason,
            modified_arguments=modified_arguments,
        )
        if remote_response is True:
            logger.info(
                f"Approval {action_label} for {request.id} was accepted by the live owner for durable resolution."
            )
            return ApprovalDecisionOutcome.ACCEPTED

        if remote_response is None and _distributed_approval_coordination_required():
            logger.warning(
                f"Approval {action_label} for {request.id} could not verify remote ownership because Redis "
                "was unavailable."
            )
            return ApprovalDecisionOutcome.REJECTED
        if (
            remote_response is False
            and _distributed_approval_coordination_required()
            and not self.redis_coordination.lease_absence_can_orphan(request)
        ):
            logger.warning(
                f"Approval {action_label} for {request.id} found no owner lease inside the liveness grace period."
            )
            return ApprovalDecisionOutcome.REJECTED
        orphan_claim = await self.redis_coordination.claim_missing_for_orphan_batch([request])
        if orphan_claim[request.id] is not True:
            return ApprovalDecisionOutcome.REJECTED
        if await self._mark_request_orphaned(request):
            raise ApprovalOrphanedError(request.id)
        return ApprovalDecisionOutcome.REJECTED

    async def _mark_request_orphaned(self, request: ApprovalRequest) -> bool:
        response = ApprovalResponse(
            request_id=request.id,
            status=ApprovalStatus.ORPHANED,
            approver="system",
            reason="Original tool execution is no longer running; approval decision cannot be applied.",
        )
        resolved = await self._resolve_request(request, response)
        return resolved is not None and resolved.status == ApprovalStatus.ORPHANED

    async def _settle_orphaned_waiter(self, request: ApprovalRequest, *, reason: str) -> None:
        """Fail a live waiter closed even when durable terminal persistence is unavailable."""
        response = ApprovalResponse(
            request_id=request.id,
            status=ApprovalStatus.ORPHANED,
            approver="system",
            reason=reason,
        )
        try:
            await self._resolve_request(request, response)
            return
        except Exception:
            logger.error(f"Failed to persist orphaned approval {request.id}", exc_info=True)
        future = self.response_futures.get(request.id)
        if future is not None and not future.done():
            with contextlib.suppress(asyncio.InvalidStateError):
                future.set_result(response)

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

    async def _persist_response_state(
        self,
        request: ApprovalRequest,
        response: ApprovalResponse,
        *,
        request_already_persisted: bool = False,
    ) -> bool:
        """Persist the latest approval lifecycle state when the request is durable."""
        if not request.conversation_id:
            return True
        if not request_already_persisted:
            await self._ensure_persisted_request(request)
        response_timestamp_iso = response.timestamp.astimezone(timezone.utc).isoformat()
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
        _artifact, matched = await ArtifactService.update_approval_artifact_state_if_pending(request.id, state)
        return matched

    async def _resolve_request(
        self,
        request: ApprovalRequest,
        response: ApprovalResponse,
    ) -> ApprovalResponse | None:
        """Persist the terminal state and resolve any live waiter.

        Guards against the race between timeout and user response:
        the first caller to mark the request as resolving persists before
        releasing the waiter, preventing tools from executing against a durable
        request that still appears pending.
        """
        future = self.response_futures.get(request.id)
        if future is not None and future.done():
            logger.info(f"Approval {request.id} already resolved, ignoring {response.status}")
            return future.result()
        if request.id in self.resolving_requests:
            logger.info(f"Approval {request.id} is already resolving, ignoring {response.status}")
            return None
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
            persisted = await self._persist_response_state(request, response)
            if persisted:
                await self._update_statistics(request, response, response.response_time_seconds or 0.0)
            else:
                winning_response = await ArtifactService.get_approval_response(request.id)
                if winning_response is None:
                    raise RuntimeError(f"Approval {request.id} terminal transition lost without a durable winner")
                response = winning_response
            future = self.response_futures.get(request.id)
            if future is None:
                await self._cleanup_request(request.id)
                return response
            if future.done():
                logger.info(f"Approval {request.id} future resolved concurrently")
                return future.result()
            try:
                future.set_result(response)
            except asyncio.InvalidStateError:
                logger.info(f"Approval {request.id} future resolved concurrently")
                return future.result()
            return response  # waiter's finally block handles cleanup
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
        await self.redis_coordination.stop_if_idle()
        self.escalation_events.pop(request_id, None)
        await self.redis_coordination.delete_state(request_id, tenant_name=request_tenant)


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


def _distributed_approval_coordination_required() -> bool:
    """Return whether this process is expected to coordinate approvals through Redis."""
    return bool(os.getenv("REDIS_URL")) or _configured_worker_count() > 1


@cache
def get_approval_manager() -> ApprovalManager:
    """Return the process-wide approval manager.

    ``functools.cache`` keeps a single instance per process so the
    approval-future map (``response_futures``) is shared across callers.
    Tests can call ``get_approval_manager.cache_clear()`` for isolation.
    """
    return ApprovalManager()
