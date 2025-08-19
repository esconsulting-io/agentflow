"""
Approval Manager Service

This service manages human approval workflows for tool calling.
Provides approval request handling, timeout management, and bypass mechanisms.
"""

import asyncio
import json
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Set
from collections import defaultdict

from ..models.approval_models import (
    ApprovalConfig, ApprovalRequest, ApprovalResponse, 
    ApprovalContext, ApprovalStats
)
from ..logging.enhanced_logger import get_logger

logger = get_logger()


class ApprovalManager:
    """
    Manages human approval workflows for tool execution.
    
    Features:
    - Async approval requests with timeout handling
    - Bypass mechanisms for non-interactive environments
    - Auto-approval based on success history
    - Statistics tracking for approval patterns
    - Escalation support
    """
    
    def __init__(self, redis_client=None, db_session=None):
        self.redis = redis_client
        self.db = db_session
        
        # In-memory storage for pending approvals
        self.pending_approvals: Dict[str, ApprovalRequest] = {}
        self.approval_futures: Dict[str, asyncio.Future] = {}
        self.approval_stats: Dict[str, ApprovalStats] = {}
        
        # Timeout tasks management
        self.timeout_tasks: Dict[str, asyncio.Task] = {}
        
        # Auto-approval cache
        self.auto_approval_cache: Set[str] = set()
        
        logger.info("ApprovalManager initialized")
    
    # Global mode to control approval behavior at runtime
    # Modes:
    #  - "enforce": require approvals according to tool settings
    #  - "auto_approve": bypass and auto-approve all tool calls
    approval_mode: str = "enforce"

    async def request_approval(
        self, 
        request: ApprovalRequest, 
        context: Optional[ApprovalContext] = None
    ) -> ApprovalResponse:
        """
        Request approval for a tool call and wait for response.
        
        Args:
            request: The approval request
            context: Additional context for approval decision
            
        Returns:
            ApprovalResponse with the decision
        """
        start_time = time.time()
        
        # 0. Global auto-approve mode
        if getattr(self, "approval_mode", "enforce") == "auto_approve":
            logger.info(f"Auto-approving tool {request.tool_name} due to global approval_mode=auto_approve")
            return ApprovalResponse(
                request_id=request.id,
                status="approved",
                reason="Globally auto-approved",
                approver="system",
                auto_approved=True
            )

        # 1. Check if approval should be bypassed (only when not enforcing)
        if getattr(self, "approval_mode", "enforce") != "enforce" and context and context.should_bypass_approval():
            logger.info(f"Bypassing approval for tool {request.tool_name} - context bypass")
            return ApprovalResponse(
                request_id=request.id,
                status="bypassed",
                reason="Bypassed due to context settings",
                approver="system"
            )
        
        # 2. Check if tool call should be bypassed due to request settings (only when not enforcing)
        if getattr(self, "approval_mode", "enforce") != "enforce" and request.is_bypassed():
            logger.info(f"Bypassing approval for tool {request.tool_name} - request bypass: {request._bypass_reason}")
            return ApprovalResponse(
                request_id=request.id,
                status="bypassed",
                reason=request._bypass_reason or "Bypassed by request",
                approver=request._bypass_source or "system"
            )
        
        # 3. Check auto-approval eligibility (disabled when enforcing)
        if getattr(self, "approval_mode", "enforce") != "enforce" and await self._should_auto_approve(request):
            logger.info(f"Auto-approving tool {request.tool_name} based on success history")
            return ApprovalResponse(
                request_id=request.id,
                status="approved",
                reason="Auto-approved based on success history",
                approver="system",
                auto_approved=True
            )
        
        # Store request for tracking
        self.pending_approvals[request.id] = request
        
        # Store in Redis if available for persistence
        if self.redis:
            await self._store_request_in_redis(request)
        
        # Create future for async waiting
        future = asyncio.Future()
        self.approval_futures[request.id] = future
        
        # Set up timeout handling
        timeout_task = asyncio.create_task(
            self._handle_timeout(request.id, request.timeout)
        )
        self.timeout_tasks[request.id] = timeout_task
        
        logger.info(f"Approval requested for tool {request.tool_name} (ID: {request.id}, timeout: {request.timeout}s)")
        
        try:
            # Wait for response or timeout
            response = await future
            
            # Record response time
            response_time = time.time() - start_time
            await self._update_stats(request.tool_id, response, response_time)
            
            return response
            
        except asyncio.CancelledError:
            logger.warning(f"Approval request {request.id} was cancelled")
            return ApprovalResponse(
                request_id=request.id,
                status="timeout",
                reason="Request was cancelled",
                approver="system"
            )
        finally:
            # Cleanup
            await self._cleanup_request(request.id)
    
    async def respond_to_approval(
        self, 
        request_id: str, 
        response: ApprovalResponse,
        approver_id: str
    ) -> bool:
        """
        Respond to an approval request.
        
        Args:
            request_id: ID of the approval request
            response: The approval response
            approver_id: ID of the user providing the response
            
        Returns:
            True if response was processed, False if request not found
        """
        if request_id not in self.approval_futures:
            logger.warning(f"Approval request {request_id} not found or already processed")
            return False
        
        # Validate approver if specific approvers are required
        request = self.pending_approvals.get(request_id)
        if request and request.approvers:
            if approver_id not in request.approvers:
                logger.warning(f"User {approver_id} not authorized to approve request {request_id}")
                return False
        
        # Set the approver
        response.approver = approver_id
        
        # Complete the future
        future = self.approval_futures[request_id]
        if not future.done():
            future.set_result(response)
            logger.info(f"Approval request {request_id} {response.status} by {approver_id}")
        
        return True

    async def wait_for_response(self, request_id: str) -> ApprovalResponse:
        """Wait for an existing approval request to be resolved and handle cleanup/stats.
        
        This is used when a request has already been pre-registered (e.g., to emit an
        approval_required event to the UI) and we need to await the decision on the
        same request ID rather than creating a duplicate request.
        """
        if request_id not in self.approval_futures:
            # If the request isn't tracked, treat as timeout-like failure for safety
            logger.warning(f"wait_for_response called for unknown approval request {request_id}")
            return ApprovalResponse(
                request_id=request_id,
                status="timeout",
                reason="Approval request not found",
                approver="system"
            )

        request = self.pending_approvals.get(request_id)
        # Fallback start time if request missing (shouldn't happen under normal flow)
        start_epoch = request.timestamp.timestamp() if request else time.time()

        try:
            response = await self.approval_futures[request_id]

            # Compute response time relative to request timestamp when available
            response_time = max(0.0, time.time() - start_epoch)
            try:
                # Update stats if we still have the original request
                if request:
                    await self._update_stats(request.tool_id, response, response_time)
            except Exception as stats_err:
                logger.warning(f"Failed to update approval stats for {request_id}: {stats_err}")

            return response
        finally:
            try:
                await self._cleanup_request(request_id)
            except Exception as cleanup_err:
                logger.warning(f"Failed to cleanup approval request {request_id}: {cleanup_err}")
    
    async def get_pending_approvals(
        self, 
        approver_id: Optional[str] = None
    ) -> List[ApprovalRequest]:
        """
        Get all pending approval requests, optionally filtered by approver.
        
        Args:
            approver_id: Optional approver ID to filter by
            
        Returns:
            List of pending approval requests
        """
        pending = []
        
        for request in self.pending_approvals.values():
            # Filter by approver if specified
            if approver_id and request.approvers:
                if approver_id not in request.approvers:
                    continue
            
            pending.append(request)
        
        return pending
    
    async def cancel_approval(self, request_id: str, reason: str = "Cancelled") -> bool:
        """Cancel a pending approval request."""
        if request_id not in self.approval_futures:
            return False
        
        future = self.approval_futures[request_id]
        if not future.done():
            response = ApprovalResponse(
                request_id=request_id,
                status="timeout",
                reason=reason,
                approver="system"
            )
            future.set_result(response)
        
        await self._cleanup_request(request_id)
        return True
    
    def create_bypass_request(
        self, 
        original_request: ApprovalRequest, 
        bypass_reason: str,
        bypass_source: str = "notebook"
    ) -> ApprovalRequest:
        """
        Create a bypassed version of an approval request.
        
        This is used for non-interactive environments where approval isn't possible.
        
        Args:
            original_request: The original approval request
            bypass_reason: Reason for bypassing approval
            bypass_source: Source of the bypass (e.g., "notebook", "script")
            
        Returns:
            New ApprovalRequest with bypass settings
        """
        bypassed_request = original_request.model_copy()
        bypassed_request._bypass_reason = bypass_reason
        bypassed_request._bypass_source = bypass_source
        
        logger.info(f"Created bypass request for tool {original_request.tool_name}: {bypass_reason}")
        return bypassed_request
    
    async def get_approval_stats(self, tool_id: str) -> Optional[ApprovalStats]:
        """Get approval statistics for a specific tool."""
        return self.approval_stats.get(tool_id)
    
    async def _should_auto_approve(self, request: ApprovalRequest) -> bool:
        """Check if a request should be auto-approved based on history."""
        tool_id = request.tool_id
        
        # Check cache first
        if tool_id in self.auto_approval_cache:
            return True
        
        # Check stats
        stats = self.approval_stats.get(tool_id)
        if not stats:
            return False
        
        # Auto-approve if tool has good success rate
        if stats.should_auto_approve(threshold=5):
            self.auto_approval_cache.add(tool_id)
            return True
        
        return False
    
    async def _handle_timeout(self, request_id: str, timeout_seconds: int):
        """Handle timeout for an approval request."""
        try:
            await asyncio.sleep(timeout_seconds)
            
            # Check if request is still pending
            if request_id in self.approval_futures:
                future = self.approval_futures[request_id]
                if not future.done():
                    # Handle escalation if configured
                    request = self.pending_approvals.get(request_id)
                    if request and request.escalation:
                        logger.info(f"Escalating timed-out approval request {request_id}")
                        # TODO: Implement escalation logic (send notifications, etc.)
                    
                    # Timeout the request
                    response = ApprovalResponse(
                        request_id=request_id,
                        status="timeout",
                        reason=f"Request timed out after {timeout_seconds} seconds",
                        approver="system"
                    )
                    future.set_result(response)
                    
                    logger.warning(f"Approval request {request_id} timed out after {timeout_seconds}s")
        
        except asyncio.CancelledError:
            # Timeout was cancelled (request was processed)
            pass
    
    async def _store_request_in_redis(self, request: ApprovalRequest):
        """Store approval request in Redis for persistence."""
        try:
            await self.redis.setex(
                f"approval:request:{request.id}",
                request.timeout + 60,  # Extra buffer
                request.model_dump_json()
            )
        except Exception as e:
            logger.warning(f"Failed to store approval request in Redis: {e}")
    
    async def _update_stats(
        self, 
        tool_id: str, 
        response: ApprovalResponse, 
        response_time: float
    ):
        """Update approval statistics for a tool."""
        if tool_id not in self.approval_stats:
            self.approval_stats[tool_id] = ApprovalStats(
                tool_id=tool_id,
                tool_name=self.pending_approvals.get(response.request_id, {}).get('tool_name', 'unknown')
            )
        
        stats = self.approval_stats[tool_id]
        stats.total_requests += 1
        
        if response.status == "approved":
            stats.approved_count += 1
        elif response.status == "denied":
            stats.denied_count += 1
        elif response.status == "modified":
            stats.modified_count += 1
        elif response.status == "timeout":
            stats.timeout_count += 1
        elif response.status == "bypassed":
            stats.bypassed_count += 1
        
        if response.auto_approved:
            stats.auto_approved_count += 1
        
        # Update average response time
        stats.avg_response_time = (
            (stats.avg_response_time * (stats.total_requests - 1) + response_time) / 
            stats.total_requests
        )
        
        # Update success rate
        stats.success_rate = stats.calculate_success_rate()
        
        # Remove from auto-approval cache if success rate drops
        if stats.success_rate < 0.9 and tool_id in self.auto_approval_cache:
            self.auto_approval_cache.remove(tool_id)
    
    async def _cleanup_request(self, request_id: str):
        """Clean up resources for a completed request."""
        # Remove from pending
        self.pending_approvals.pop(request_id, None)
        
        # Remove future
        self.approval_futures.pop(request_id, None)
        
        # Cancel timeout task
        timeout_task = self.timeout_tasks.pop(request_id, None)
        if timeout_task and not timeout_task.done():
            timeout_task.cancel()
        
        # Clean up Redis if available
        if self.redis:
            try:
                await self.redis.delete(f"approval:request:{request_id}")
            except Exception as e:
                logger.warning(f"Failed to clean up Redis entry: {e}")


# Global approval manager instance
approval_manager: Optional[ApprovalManager] = None


def get_approval_manager() -> ApprovalManager:
    """Get the global approval manager instance."""
    global approval_manager
    if approval_manager is None:
        approval_manager = ApprovalManager()
    return approval_manager


def set_approval_manager(manager: ApprovalManager):
    """Set the global approval manager instance."""
    global approval_manager
    approval_manager = manager