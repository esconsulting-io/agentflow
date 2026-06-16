"""
Approval manager for user approval workflows in tool calling.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from functools import cache
import time
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import (
    ApprovalConfig,
    ApprovalDeniedError,
    ApprovalNotFoundError,
    ApprovalPermissionError,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalStats,
    ApprovalStatus,
    ApprovalTimeoutError,
)
from framework.services.artifact_service import ArtifactService
from framework.services.bypass_manager import get_bypass_manager
from framework.utils.async_tasks import fire_and_forget

logger = get_logger()


class ApprovalManager:
    """Approval manager for tool calling workflows."""

    def __init__(self, redis_client=None, db_session=None):
        self.redis = redis_client
        self.db = db_session
        self.pending_requests: dict[str, ApprovalRequest] = {}
        self.response_futures: dict[str, asyncio.Future] = {}
        self.timeout_tasks: dict[str, asyncio.Task] = {}
        self.resolving_requests: set[str] = set()
        self.approval_stats: dict[str, ApprovalStats] = {}
        self.auto_approval_cache: set[str] = set()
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
        self.pending_requests[request.id] = request
        fire_and_forget(self._persist_request_background(request), description="persist approval request")

        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self.response_futures[request.id] = future
        self.timeout_tasks[request.id] = asyncio.create_task(
            self._handle_request_timeout(
                request.id,
                request.timeout_seconds,
                config.escalate_on_timeout,
            )
        )
        return future

    async def request_approval(
        self, request: ApprovalRequest, config: ApprovalConfig | None = None
    ) -> ApprovalResponse:
        """Request approval for a tool call and wait for response."""
        if not request.user_id:
            raise ValueError("Approval requests require user_id")
        start_time = time.monotonic()
        config = config or self.default_config

        bypass_manager = get_bypass_manager()
        should_bypass, bypass_reason = bypass_manager.should_bypass_approval(request)

        if should_bypass:
            logger.info(f"Bypassing approval for {request.tool_name}: {bypass_reason}")
            response = ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.BYPASSED,
                approver="system",
                reason=bypass_reason,
                response_time_seconds=time.monotonic() - start_time,
            )
            await self._persist_response_state(request, response)
            return response

        if request.is_expired():
            response = ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.TIMEOUT,
                approver="system",
                reason=f"Request timed out after {request.timeout_seconds} seconds",
                response_time_seconds=time.monotonic() - start_time,
            )
            await self._persist_response_state(request, response)
            raise ApprovalTimeoutError(request.id, request.timeout_seconds)

        if await self._should_auto_approve(request, config):
            response = ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.APPROVED,
                approver="system",
                reason="Auto-approved based on success history",
                response_time_seconds=time.monotonic() - start_time,
                auto_approved=True,
            )
            await self._persist_response_state(request, response)
            await self._update_statistics(request, response, time.monotonic() - start_time)
            return response

        future = await self.register_pending_request(request, config)

        try:
            response = await future
            response_time = time.monotonic() - start_time
            response.response_time_seconds = response_time
            await self._update_statistics(request, response, response_time)

            if response.status == ApprovalStatus.DENIED:
                raise ApprovalDeniedError(request.id, response.approver, response.reason)
            elif response.status == ApprovalStatus.TIMEOUT:
                raise ApprovalTimeoutError(request.id, request.timeout_seconds)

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
            await self._update_statistics(request, response, time.monotonic() - start_time)
            raise

        finally:
            # Always cleanup resources
            await self._cleanup_request(request.id)

    async def respond_to_approval(
        self,
        request_id: str,
        status: ApprovalStatus,
        approver_id: str,
        reason: str | None = None,
        modified_arguments: dict[str, Any] | None = None,
    ) -> bool:
        """Respond to an approval request."""
        request = await self.get_approval_request(request_id)
        if not request:
            raise ApprovalNotFoundError(request_id)
        if approver_id != request.user_id:
            raise ApprovalPermissionError(approver_id, request_id)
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
        if in_memory is not None:
            return in_memory
        persisted = await ArtifactService.get_approval_request(request_id)
        if persisted is not None:
            return persisted
        return None

    async def get_pending_approvals(
        self, approver_id: str | None = None, include_expired: bool = False
    ) -> list[ApprovalRequest]:
        """Get pending approval requests, optionally filtered by approver."""
        requests_by_id: dict[str, ApprovalRequest] = dict(self.pending_requests)
        needs_durable_lookup = not requests_by_id or any(request.conversation_id for request in requests_by_id.values())
        if needs_durable_lookup:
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
        request = await self.get_approval_request(request_id)
        if not request:
            return False
        if canceller_id != request.user_id:
            raise ApprovalPermissionError(canceller_id, request_id)
        if request.status != ApprovalStatus.PENDING:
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
        return self.approval_stats.get(tool_id)

    async def get_all_statistics(self) -> dict[str, ApprovalStats]:
        """Get approval statistics for all tools."""
        return self.approval_stats.copy()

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

    async def _should_auto_approve(self, request: ApprovalRequest, config: ApprovalConfig) -> bool:
        """Check if request should be auto-approved based on history."""
        if config.auto_approve_after_success <= 0:
            return False
        if request.tool_id in self.auto_approval_cache:
            return True
        stats = self.approval_stats.get(request.tool_id)
        if stats and stats.should_auto_approve(min_requests=config.auto_approve_after_success, min_success_rate=0.95):
            self.auto_approval_cache.add(request.tool_id)
            return True
        return False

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

    async def _store_request_in_redis(self, request: ApprovalRequest):
        """Store approval request in Redis."""
        if not self.redis:
            return
        try:
            await self.redis.setex(
                f"approval:request:{request.id}",
                request.timeout_seconds + 60,
                request.model_dump_json(),
            )
        except (ConnectionError, TimeoutError, ValueError) as e:
            logger.warning(f"Failed to persist approval request {request.id} to Redis: {e}")

    async def _update_statistics(self, request: ApprovalRequest, response: ApprovalResponse, response_time: float):
        """Update approval statistics for a tool.

        Serialized under ``_stats_lock``: the per-tool ``ApprovalStats`` and the
        ``auto_approval_cache`` are process-shared singleton state, so an
        unguarded read-modify-write would tear the running average and
        ``success_rate`` under concurrent approvals — and that ratio drives the
        auto-approval decision.
        """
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

            if response.status == ApprovalStatus.APPROVED:
                stats.approved_count += 1
            elif response.status == ApprovalStatus.DENIED:
                stats.denied_count += 1
            elif response.status == ApprovalStatus.TIMEOUT:
                stats.timeout_count += 1
            elif response.status == ApprovalStatus.BYPASSED:
                stats.bypassed_count += 1
            elif response.status == ApprovalStatus.CANCELLED:
                stats.cancelled_count += 1

            if response.auto_approved:
                stats.auto_approved_count += 1

            if response_time > 0:
                stats.avg_response_time = (
                    stats.avg_response_time * (stats.total_requests - 1) + response_time
                ) / stats.total_requests

            stats.success_rate = stats.calculate_success_rate()

            if stats.success_rate < 0.9 and request.tool_id in self.auto_approval_cache:
                self.auto_approval_cache.remove(request.tool_id)

    async def _persist_request_background(self, request: ApprovalRequest):
        """Persist approval artifact and Redis state without blocking the caller."""
        try:
            await self._ensure_persisted_request(request)
        except (ConnectionError, TimeoutError, ValueError):
            logger.warning(f"Failed to persist approval artifact for {request.id}", exc_info=True)
        try:
            if self.redis:
                await self._store_request_in_redis(request)
        except (ConnectionError, TimeoutError, ValueError):
            logger.warning(f"Failed to store approval in Redis for {request.id}", exc_info=True)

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
            "auto_approved": response.auto_approved,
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
        elif response.status == ApprovalStatus.BYPASSED:
            state["bypassed_at"] = response_timestamp_iso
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
            await self._persist_response_state(request, response)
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

    async def _cleanup_request(self, request_id: str):
        """Clean up resources for a completed request."""
        self.pending_requests.pop(request_id, None)
        self.response_futures.pop(request_id, None)
        self.resolving_requests.discard(request_id)
        timeout_task = self.timeout_tasks.pop(request_id, None)
        if timeout_task and not timeout_task.done():
            timeout_task.cancel()
        if self.redis:
            try:
                await self.redis.delete(f"approval:request:{request_id}")
            except (ConnectionError, TimeoutError, ValueError) as e:
                logger.warning(f"Failed to delete approval request {request_id} from Redis: {e}")


@cache
def get_approval_manager() -> ApprovalManager:
    """Return the process-wide approval manager.

    ``functools.cache`` keeps a single instance per process so the
    approval-future map (``response_futures``) is shared across callers.
    Tests can call ``get_approval_manager.cache_clear()`` for isolation.
    """
    return ApprovalManager()
