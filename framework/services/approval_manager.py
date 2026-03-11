"""
Approval manager for user approval workflows in tool calling.
"""
import asyncio
import inspect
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
from framework.services.bypass_manager import get_bypass_manager

logger = get_logger()


class ApprovalManager:
    """Approval manager for tool calling workflows."""

    def __init__(self, redis_client=None, db_session=None):
        self.redis = redis_client
        self.db = db_session
        self.pending_requests: dict[str, ApprovalRequest] = {}
        self.response_futures: dict[str, asyncio.Future] = {}
        self.timeout_tasks: dict[str, asyncio.Task] = {}
        self.approval_stats: dict[str, ApprovalStats] = {}
        self.auto_approval_cache: set[str] = set()
        self.default_config = ApprovalConfig()
        logger.info("ApprovalManager initialized")

    async def request_approval(self, request: ApprovalRequest, config: ApprovalConfig | None = None) -> ApprovalResponse:
        """Request approval for a tool call and wait for response."""
        start_time = time.time()
        config = config or self.default_config

        bypass_manager = get_bypass_manager()
        should_bypass, bypass_reason = bypass_manager.should_bypass_approval(request)

        if should_bypass:
            logger.info(f"Bypassing approval for {request.tool_name}: {bypass_reason}")
            return ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.BYPASSED,
                approver="system",
                reason=bypass_reason,
                response_time_seconds=time.time() - start_time,
            )

        if request.is_expired():
            raise ApprovalTimeoutError(request.id, request.timeout_seconds)

        if await self._should_auto_approve(request, config):
            response = ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.APPROVED,
                approver="system",
                reason="Auto-approved based on success history",
                response_time_seconds=time.time() - start_time,
                auto_approved=True,
            )
            await self._update_statistics(request, response, time.time() - start_time)
            return response

        self.pending_requests[request.id] = request
        if self.redis:
            await self._store_request_in_redis(request)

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

        try:
            response = await future
            response_time = time.time() - start_time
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
                response_time_seconds=time.time() - start_time,
            )
            await self._update_statistics(request, response, time.time() - start_time)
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
    ) -> bool:
        """Respond to an approval request."""
        if request_id not in self.response_futures:
            raise ApprovalNotFoundError(request_id)
        request = self.pending_requests.get(request_id)
        if not request:
            raise ApprovalNotFoundError(request_id)
        if request.user_id and approver_id != request.user_id:
            raise ApprovalPermissionError(approver_id, request_id)

        response = ApprovalResponse(
            request_id=request_id,
            status=status,
            approver=approver_id,
            reason=reason,
        )
        future = self.response_futures[request_id]
        if not future.done():
            future.set_result(response)
            logger.info(f"Approval {request_id} {status.value} by {approver_id}")
        return True

    async def get_pending_approvals(self, approver_id: str | None = None, include_expired: bool = False) -> list[ApprovalRequest]:
        """Get pending approval requests, optionally filtered by approver."""
        pending: list[ApprovalRequest] = []
        for req in self.pending_requests.values():
            if not include_expired and req.is_expired():
                continue
            if approver_id and req.user_id and req.user_id != approver_id:
                continue
            pending.append(req)
        return sorted(pending, key=lambda r: r.timestamp, reverse=True)

    async def cancel_approval(self, request_id: str, reason: str = "Cancelled by user", canceller_id: str = "system") -> bool:
        """Cancel a pending approval request."""
        if request_id not in self.response_futures:
            return False
        future = self.response_futures[request_id]
        if not future.done():
            future.set_result(ApprovalResponse(
                request_id=request_id,
                status=ApprovalStatus.CANCELLED,
                approver=canceller_id,
                reason=reason,
            ))
            logger.info(f"Approval {request_id} cancelled by {canceller_id}")
        await self._cleanup_request(request_id)
        return True

    async def get_approval_statistics(self, tool_id: str) -> ApprovalStats | None:
        """Get approval statistics for a specific tool."""
        return self.approval_stats.get(tool_id)

    async def get_all_statistics(self) -> dict[str, ApprovalStats]:
        """Get approval statistics for all tools."""
        return self.approval_stats.copy()

    async def cleanup_expired_requests(self):
        """Clean up expired approval requests."""
        expired_ids = [req_id for req_id, req in self.pending_requests.items() if req.is_expired()]
        for request_id in expired_ids:
            await self.cancel_approval(request_id, "Request expired")
        if expired_ids:
            logger.info(f"Cleaned up {len(expired_ids)} expired requests")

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
        """Handle timeout for an approval request."""
        try:
            await asyncio.sleep(timeout_seconds)
            if request_id in self.response_futures:
                future = self.response_futures[request_id]
                if not future.done():
                    escalated = False
                    if escalate_on_timeout:
                        escalate_timeout = getattr(self, "escalate_timeout", None)
                        if callable(escalate_timeout):
                            result = escalate_timeout(request_id)
                            if inspect.isawaitable(result):
                                await result
                            escalated = True
                    future.set_result(ApprovalResponse(
                        request_id=request_id,
                        status=ApprovalStatus.TIMEOUT,
                        approver="system",
                        reason=f"Request timed out after {timeout_seconds} seconds",
                        escalated=escalated,
                    ))
                    logger.warning(f"Approval {request_id} timed out")
        except asyncio.CancelledError:
            pass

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
        except Exception:
            pass

    async def _update_statistics(self, request: ApprovalRequest, response: ApprovalResponse, response_time: float):
        """Update approval statistics for a tool."""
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
            stats.avg_response_time = (stats.avg_response_time * (stats.total_requests - 1) + response_time) / stats.total_requests

        stats.success_rate = stats.calculate_success_rate()

        if stats.success_rate < 0.9 and request.tool_id in self.auto_approval_cache:
            self.auto_approval_cache.remove(request.tool_id)

    async def _cleanup_request(self, request_id: str):
        """Clean up resources for a completed request."""
        self.pending_requests.pop(request_id, None)
        self.response_futures.pop(request_id, None)
        timeout_task = self.timeout_tasks.pop(request_id, None)
        if timeout_task and not timeout_task.done():
            timeout_task.cancel()
        if self.redis:
            try:
                await self.redis.delete(f"approval:request:{request_id}")
            except Exception:
                pass


_approval_manager: ApprovalManager | None = None


def get_approval_manager() -> ApprovalManager:
    """Get global approval manager instance."""
    global _approval_manager
    if _approval_manager is None:
        _approval_manager = ApprovalManager()
    return _approval_manager
