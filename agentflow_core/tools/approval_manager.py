"""
Approval manager for user approval workflows in tool calling.
"""

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cache
from typing import TYPE_CHECKING, Any, Literal

import sqlalchemy as sa

from agentflow_core.approvals.approval_redis_coordination import ApprovalRedisCoordinator, RemoteApprovalOutcome
from agentflow_core.approvals.approval_statistics import ApprovalDashboardStatistics, load_approval_statistics
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.json_contract import json_values_equal
from agentflow_core.config.settings import settings, settings as config_settings
from agentflow_core.database.base import PendingApprovalPosition
from agentflow_core.database.connection import require_resolved_tenant_name, tenant_write_scope
from agentflow_core.database.migration_models import ApprovalDispatchWait, ArtifactInstance, BatchJob
from agentflow_core.database.queue_claim import skip_locked_select
from agentflow_core.execution import dispatch_wait_queries
from agentflow_core.execution.dispatch_wait_queries import active_dispatch_wait_ids
from agentflow_core.models.approval_models import (
    ApprovalArgumentsLockedError,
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
    ApprovalTimelineState,
    ApprovalTimeoutError,
    PendingApprovalPage,
    pending_approval_sort_key,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.redis_pool import get_shared_redis

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

_HUMAN_DECISION_STATUSES = frozenset({ApprovalStatus.APPROVED, ApprovalStatus.DENIED})
_BACKEND_TERMINAL_STATUSES = frozenset(
    {
        ApprovalStatus.TIMEOUT,
        ApprovalStatus.CANCELLED,
        ApprovalStatus.ORPHANED,
    }
)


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
        self.request_tenants: dict[str, str] = {}
        self.resolving_requests: set[str] = set()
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
        tenant = require_resolved_tenant_name()
        if request.id in self.request_tenants and self.request_tenants[request.id] != tenant:
            raise ValueError("Approval request id is already bound to another tenant")
        await self._ensure_persisted_request(request)
        self.pending_requests[request.id] = request
        self.request_tenants[request.id] = tenant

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

        if request.is_expired():
            response = ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.TIMEOUT,
                approver="system",
                reason=f"Request timed out after {request.timeout_seconds} seconds",
            )
            await self._persist_response_state(request, response)
            raise ApprovalTimeoutError(request.id, request.timeout_seconds)

        future = await self.register_pending_request(
            request,
            escalate_on_timeout=escalate_on_timeout,
        )

        try:
            response = await future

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
            )
            await self._persist_response_state(request, response)
            raise

        finally:
            # Always cleanup resources
            await self._cleanup_request(request.id)

    @staticmethod
    def _require_editable_arguments(
        request: ApprovalRequest, status: ApprovalStatus, modified_arguments: dict[str, Any] | None
    ) -> None:
        if (
            status == ApprovalStatus.APPROVED
            and modified_arguments is not None
            and (not request.arguments_editable or request.server_evidence is not None)
            and not json_values_equal(modified_arguments, request.arguments)
        ):
            raise ApprovalArgumentsLockedError()

    async def respond_to_approval(
        self,
        request_id: str,
        status: ApprovalStatus | str,
        approver_id: str,
        reason: str | None = None,
        modified_arguments: JsonObject | None = None,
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

        self._require_editable_arguments(request, status, modified_arguments)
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

    def _local_pending_requests(
        self, *, approver_id: str | None, tool_name: str | None, include_expired: bool
    ) -> list[ApprovalRequest]:
        """Pending requests that exist only in this process.

        A conversation-scoped request is persisted before it is registered (``_ensure_persisted_request``), so the
        database is its single source. Only a request with no conversation has no durable row; those are bounded
        by this process's live approval waiters.
        """
        return [
            request
            for request_id, request in self.pending_requests.items()
            if request.conversation_id is None
            and self._request_matches_current_tenant(request_id)
            and request.status == ApprovalStatus.PENDING
            and (include_expired or not request.is_expired())
            and (not approver_id or request.user_id == approver_id)
            and (tool_name is None or request.tool_name.lower() == tool_name.lower())
        ]

    async def get_pending_approvals(
        self,
        approver_id: str | None = None,
        include_expired: bool = False,
        *,
        conversation_id: str | None = None,
    ) -> list[ApprovalRequest]:
        """Every pending request matching the filters; status, approver and expiry are SQL predicates."""
        stored = await ArtifactService.list_pending_approval_requests(
            approver_id=approver_id or None,
            tool_name=None,
            include_expired=include_expired,
            limit=None,
            conversation_id=conversation_id,
        )
        local = (
            []
            if conversation_id is not None
            else self._local_pending_requests(approver_id=approver_id, tool_name=None, include_expired=include_expired)
        )
        return sorted([*stored.approvals, *local], key=pending_approval_sort_key, reverse=True)

    async def get_pending_approval_page(
        self,
        *,
        approver_id: str,
        tool_name: str | None,
        include_expired: bool,
        limit: int,
        after: PendingApprovalPosition | None,
        legacy_offset: int = 0,
    ) -> PendingApprovalPage:
        """One page of the approver's pending requests after ``after``, with the totals of every match.

        The persisted page is read with ``LIMIT limit + 1``; process-local requests (no conversation) are merged in
        the same order, so a page never loads the tenant's approval history.

        ``legacy_offset`` (an old client's ``page``, until the release after ES-1039) reads that many more rows and
        skips them after the merge: a SQL OFFSET on the persisted rows alone would miscount the local ones.
        """
        skip = max(legacy_offset, 0)
        stored = await ArtifactService.list_pending_approval_requests(
            approver_id=approver_id,
            tool_name=tool_name,
            include_expired=include_expired,
            limit=skip + limit + 1,
            after=after,
            include_counts=True,
        )
        local = self._local_pending_requests(
            approver_id=approver_id, tool_name=tool_name, include_expired=include_expired
        )
        after_key = None if after is None else (after.escalated, after.timestamp, after.id)
        merged = sorted(
            [
                *stored.approvals,
                *(r for r in local if after_key is None or pending_approval_sort_key(r) < after_key),
            ],
            key=pending_approval_sort_key,
            reverse=True,
        )
        return PendingApprovalPage(
            approvals=merged[skip : skip + limit],
            total=stored.total + len(local),
            expired=stored.expired + sum(1 for request in local if request.is_expired()),
            has_more=len(merged) > skip + limit,
        )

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
                                event="approval.cancel.owner_notify_failed",
                            )
            except Exception:  # noqa: BLE001 - one approval failure must not strand sibling cancellations
                logger.warning(
                    f"Failed to cancel approval {request.id} for execution {request.call_id}",
                    exc_info=True,
                    event="approval.cancel_failed",
                )
                continue
            if resolved is not None and resolved.status == ApprovalStatus.CANCELLED:
                cancelled.append(request)
        return cancelled

    async def get_approval_statistics(self, tool_id: str) -> ApprovalStats | None:
        return (await load_approval_statistics(tool_id=tool_id)).tools.get(tool_id)

    async def get_all_statistics(self) -> dict[str, ApprovalStats]:
        return (await load_approval_statistics()).tools

    async def get_dashboard_statistics(self, approver_id: str) -> ApprovalDashboardStatistics:
        return (await load_approval_statistics(approver_id=approver_id, include_tools=False)).dashboard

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
        pending = [
            request
            for request in await self.get_pending_approvals(include_expired=False)
            if request.id not in self.response_futures
        ]
        durable = [request for request in pending if request.dispatch_wait_job_id is not None][:100]
        durable_orphaned = 0
        if durable:
            active_ids = await active_dispatch_wait_ids(durable)
            for request in durable:
                if request.id not in active_ids and await self._mark_request_orphaned(request):
                    durable_orphaned += 1
        requests = [request for request in pending if request.dispatch_wait_job_id is None]
        request_existence = await self.redis_coordination.request_existence_batch(requests)
        orphan_candidates: list[ApprovalRequest] = []
        for request in requests:
            redis_request_exists = request_existence[request.id]
            if redis_request_exists is None:
                logger.warning(
                    f"Skipping orphan cleanup for approval {request.id}: Redis liveness check unavailable",
                    event="approval.orphan_cleanup.liveness_unavailable",
                )
                continue
            if redis_request_exists:
                continue
            if _distributed_approval_coordination_required() and not self.redis_coordination.lease_absence_can_orphan(
                request
            ):
                continue
            orphan_candidates.append(request)

        orphan_claims = await self.redis_coordination.claim_missing_for_orphan_batch(orphan_candidates)
        orphaned = durable_orphaned
        for request in orphan_candidates:
            claimed = orphan_claims[request.id]
            if claimed is None:
                logger.warning(
                    f"Skipping orphan cleanup for approval {request.id}: Redis orphan claim unavailable",
                    event="approval.orphan_cleanup.claim_unavailable",
                )
                continue
            if not claimed:
                continue
            if await self._mark_request_orphaned(request):
                orphaned += 1
        if orphaned:
            logger.warning(f"Marked {orphaned} orphaned approval request(s)", event="approval.orphan_cleanup.marked")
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
        # A request resolved before the timeout fires cancels this task here;
        # the cancellation ends it.
        await asyncio.sleep(timeout_seconds)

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
                logger.warning(f"Approval {request_id} escalated after timeout", event="approval.timeout.escalated")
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
            logger.warning(f"Approval {request_id} timed out", event="approval.timeout")
        except Exception:
            logger.error(
                f"Approval timeout handler for {request_id} raised; future will be set in finally",
                exc_info=True,
                event="approval.timeout.handler_failed",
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
        return self.request_tenants.get(request_id) == require_resolved_tenant_name()

    def _request_tenant(self, request_id: str) -> str:
        tenant = self.request_tenants.get(request_id)
        return tenant if tenant is not None else require_resolved_tenant_name()

    async def _settle_waiter_from_durable_terminal(self, request_id: str) -> bool | None:
        """Return terminal, pending, or unavailable after reconciling durable state."""
        try:
            response = await ArtifactService.get_approval_response(request_id)
        except Exception:  # noqa: BLE001 - a transient durable read failure must leave the waiter pending
            logger.warning(
                f"Failed reading durable approval response for {request_id}",
                exc_info=True,
                event="approval.durable_response.read_failed",
            )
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

        self._require_editable_arguments(request, status, modified_arguments)
        if request.dispatch_wait_job_id is not None:
            if not await dispatch_wait_queries.dispatch_wait_is_active(request):
                return ApprovalDecisionOutcome.REJECTED
            resolved = await self._resolve_request(
                request,
                ApprovalResponse(
                    request_id=request.id,
                    status=status,
                    approver=actor_id,
                    reason=reason,
                    modified_arguments=modified_arguments if status == ApprovalStatus.APPROVED else None,
                ),
            )
            return (
                ApprovalDecisionOutcome.APPLIED
                if resolved is not None and resolved.status == status
                else ApprovalDecisionOutcome.REJECTED
            )

        remote_response = await self.redis_coordination.respond(
            request=request,
            status=status,
            approver_id=actor_id,
            reason=reason,
            modified_arguments=modified_arguments,
        )
        if remote_response == RemoteApprovalOutcome.ACCEPTED:
            logger.info(
                f"Approval {action_label} for {request.id} was accepted by the live owner for durable resolution."
            )
            return ApprovalDecisionOutcome.ACCEPTED

        if remote_response == RemoteApprovalOutcome.ALREADY_DECIDED:
            return ApprovalDecisionOutcome.REJECTED
        if remote_response == RemoteApprovalOutcome.UNAVAILABLE and _distributed_approval_coordination_required():
            logger.warning(
                f"Approval {action_label} for {request.id} could not verify remote ownership because Redis "
                "was unavailable.",
                event="approval.ownership.redis_unavailable",
            )
            return ApprovalDecisionOutcome.REJECTED
        if (
            remote_response == RemoteApprovalOutcome.NO_OWNER
            and _distributed_approval_coordination_required()
            and not self.redis_coordination.lease_absence_can_orphan(request)
        ):
            logger.warning(
                f"Approval {action_label} for {request.id} found no owner lease inside the liveness grace period.",
                event="approval.ownership.lease_missing",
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
            logger.error(
                f"Failed to persist orphaned approval {request.id}",
                exc_info=True,
                event="approval.orphan.persist_failed",
            )
        future = self.response_futures.get(request.id)
        if future is not None and not future.done():
            with contextlib.suppress(asyncio.InvalidStateError):
                future.set_result(response)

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
        response.response_time_seconds = ApprovalTimelineState.from_request(
            request, response.status, response.timestamp
        ).response_time_seconds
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
        dispatch_kwargs = (
            {"required_dispatch_job_id": request.dispatch_wait_job_id}
            if request.dispatch_wait_job_id is not None and response.status in _HUMAN_DECISION_STATUSES
            else {}
        )
        _artifact, matched = await ArtifactService.update_approval_artifact_state_if_pending(
            request.id, state, **dispatch_kwargs
        )
        if request.dispatch_wait_job_id is not None:
            await queue_resolved_dispatch_waits(approval_id=request.id)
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
            if (
                future is None
                and request.dispatch_wait_job_id is None
                and response.status not in _BACKEND_TERMINAL_STATUSES
            ):
                response = ApprovalResponse(
                    request_id=request.id,
                    status=ApprovalStatus.ORPHANED,
                    approver="system",
                    reason="Original tool execution is no longer running; approval decision cannot be applied.",
                )
            persisted = await self._persist_response_state(request, response)
            if not persisted:
                winning_response = await ArtifactService.get_approval_response(request.id)
                if winning_response is None:
                    if request.dispatch_wait_job_id is not None:
                        return None
                    raise RuntimeError(f"Approval {request.id} terminal transition lost without a durable winner")
                response = winning_response
            future = self.response_futures.get(request.id)
            if future is None:
                if request.dispatch_wait_job_id is None:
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
        if request_id in self.pending_requests and not self._request_matches_current_tenant(request_id):
            raise ApprovalNotFoundError(request_id)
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


def _distributed_approval_coordination_required() -> bool:
    """Return whether this process is expected to coordinate approvals through Redis."""
    return bool(config_settings.REDIS_URL) or settings.http_worker_count > 1


@cache
def get_approval_manager() -> ApprovalManager:
    """Return the process-wide approval manager.

    ``functools.cache`` keeps a single instance per process so the
    approval-future map (``response_futures``) is shared across callers.
    Tests can call ``get_approval_manager.cache_clear()`` for isolation.
    """
    return ApprovalManager()


@dataclass(frozen=True)
class DurableDispatchApproval:
    request: ApprovalRequest
    response: ApprovalResponse | None
    job_id: str
    protocol: Literal["background_v1", "foreground_v1"] = "background_v1"


def dispatch_request_payload(request: ApprovalRequest) -> JsonObject:
    payload = request.model_dump(mode="json")
    payload["dispatch_wait_job_id"] = request.dispatch_wait_job_id
    if request.server_evidence is not None:
        payload["server_evidence"] = request.server_evidence.model_dump(mode="json")
    return payload


async def ensure_dispatch_approval_card(
    request: ApprovalRequest,
) -> tuple[ApprovalRequest, ApprovalResponse | None]:
    # The durable intent precedes the card. A crash between them reconstructs
    # the same card and ID from this server-owned request, never a new approval.
    persisted = await ArtifactService.get_approval_request(request.id)
    if persisted is None:
        if await ArtifactService.create_approval_artifact(request) is None:
            raise RuntimeError("Durable approval card could not be persisted")
        persisted = request
    expected = dispatch_request_payload(request)
    actual = dispatch_request_payload(persisted)
    actual["status"] = ApprovalStatus.PENDING.value
    if not json_values_equal(expected, actual):
        raise PermissionError("Durable approval card does not match its admitted request")
    response = await ArtifactService.get_approval_response(request.id)
    if response is None and persisted.is_expired():
        response = await get_approval_manager()._resolve_request(
            persisted,
            ApprovalResponse(
                request_id=persisted.id,
                status=ApprovalStatus.TIMEOUT,
                approver="system",
                reason=f"Request timed out after {persisted.timeout_seconds} seconds",
            ),
        )
    return persisted, response


async def queue_resolved_dispatch_waits(
    *, approval_id: str | None = None, session: "AsyncSession | None" = None
) -> int:
    """Recover a decision/queue crash gap in one bounded, locked database operation.

    A caller that passes ``session`` joins its open transaction and commits the wake itself.
    """
    async with tenant_write_scope(session) as write_session:
        ready = skip_locked_select(
            sa.select(BatchJob.id)
            .join(ApprovalDispatchWait, ApprovalDispatchWait.job_id == BatchJob.id)
            .join(ArtifactInstance, ArtifactInstance.id == ApprovalDispatchWait.approval_id)
            .where(
                BatchJob.status == "queued",
                ApprovalDispatchWait.parked_at.is_not(None),
                BatchJob.job_metadata["config"]["approval_wait_id"].astext == ApprovalDispatchWait.approval_id,
                ArtifactInstance.artifact_type == "approval_request",
                ArtifactInstance.state["status"].astext.in_(
                    tuple(status.value for status in ApprovalStatus if status != ApprovalStatus.PENDING)
                ),
                sa.or_(BatchJob.run_after.is_(None), BatchJob.run_after > sa.func.now()),
            )
            .order_by(ApprovalDispatchWait.parked_at, BatchJob.id)
            .limit(100),
            of=BatchJob,
        )
        if approval_id is not None:
            ready = ready.where(ApprovalDispatchWait.approval_id == approval_id)
        ids = ready.cte("ready_approval_dispatches")
        result = await write_session.execute(
            sa.update(BatchJob)
            .where(BatchJob.id.in_(sa.select(ids.c.id)))
            .values(run_after=sa.func.now())
            .returning(BatchJob.id)
        )
        return len(result.scalars().all())
