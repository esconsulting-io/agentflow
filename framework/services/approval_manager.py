"""
Enhanced Approval Manager Service

This service manages human approval workflows for tool calling with improved
architecture, better error handling, and cleaner integration.
"""

import asyncio
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Set, Any
from collections import defaultdict

from ..models.approval_models import (
    ApprovalConfig, ApprovalRequest, ApprovalResponse, ApprovalStats,
    ApprovalStatus, ApprovalError, ApprovalTimeoutError, ApprovalDeniedError,
    ApprovalNotFoundError, ApprovalPermissionError
)
from .bypass_manager import get_bypass_manager
from ..logging.enhanced_logger import get_logger

logger = get_logger()


class ApprovalManager:
    """
    Enhanced approval manager with cleaner architecture and better error handling.
    
    Features:
    - Centralized bypass logic via BypassManager
    - Better async patterns and resource management
    - Comprehensive statistics tracking  
    - Robust timeout and cleanup handling
    - Specific error types for different failure modes
    - Optional persistence (Redis/Database)
    """
    
    def __init__(self, redis_client=None, db_session=None):
        self.redis = redis_client
        self.db = db_session
        
        # Core state management
        self.pending_requests: Dict[str, ApprovalRequest] = {}
        self.response_futures: Dict[str, asyncio.Future] = {}
        self.timeout_tasks: Dict[str, asyncio.Task] = {}
        
        # Statistics and caching
        self.approval_stats: Dict[str, ApprovalStats] = {}
        self.auto_approval_cache: Set[str] = set()
        
        # Configuration
        self.default_config = ApprovalConfig()
        
        logger.info("Enhanced ApprovalManager initialized")
    
    async def request_approval(
        self, 
        request: ApprovalRequest, 
        config: Optional[ApprovalConfig] = None
    ) -> ApprovalResponse:
        """
        Request approval for a tool call and wait for response.
        
        Args:
            request: The approval request
            config: Optional approval configuration override
            
        Returns:
            ApprovalResponse with the decision
            
        Raises:
            ApprovalTimeoutError: If request times out
            ApprovalDeniedError: If request is denied
            ApprovalError: For other errors
        """
        start_time = time.time()
        config = config or self.default_config
        
        # Check bypass conditions first
        bypass_manager = get_bypass_manager()
        should_bypass, bypass_reason = bypass_manager.should_bypass_approval(request)
        
        if should_bypass:
            logger.info(f"Bypassing approval for {request.tool_name}: {bypass_reason}")
            return ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.BYPASSED,
                approver="system",
                reason=bypass_reason,
                response_time_seconds=time.time() - start_time
            )
        
        # Check if request has expired before processing
        if request.is_expired():
            logger.warning(f"Approval request {request.id} has already expired")
            raise ApprovalTimeoutError(request.id, request.timeout_seconds)
        
        # Check auto-approval eligibility  
        if await self._should_auto_approve(request, config):
            logger.info(f"Auto-approving {request.tool_name} based on success history")
            response = ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.APPROVED,
                approver="system",
                reason="Auto-approved based on success history",
                response_time_seconds=time.time() - start_time,
                auto_approved=True
            )
            await self._update_statistics(request, response, time.time() - start_time)
            return response
        
        # Store request for processing
        self.pending_requests[request.id] = request
        
        # Persist to Redis if available
        if self.redis:
            await self._store_request_in_redis(request)
        
        # Create response future
        future = asyncio.Future()
        self.response_futures[request.id] = future
        
        # Set up timeout handling
        timeout_task = asyncio.create_task(
            self._handle_request_timeout(request.id, request.timeout_seconds)
        )
        self.timeout_tasks[request.id] = timeout_task
        
        logger.info(
            f"Approval requested for {request.tool_name} "
            f"(ID: {request.id}, timeout: {request.timeout_seconds}s)"
        )
        
        try:
            # Wait for response or timeout
            response = await future
            
            # Record performance metrics
            response_time = time.time() - start_time
            response.response_time_seconds = response_time
            
            # Update statistics
            await self._update_statistics(request, response, response_time)
            
            # Handle specific response types
            if response.status == ApprovalStatus.DENIED:
                raise ApprovalDeniedError(request.id, response.approver, response.reason)
            elif response.status == ApprovalStatus.TIMEOUT:
                raise ApprovalTimeoutError(request.id, request.timeout_seconds)
            
            return response
            
        except asyncio.CancelledError:
            logger.warning(f"Approval request {request.id} was cancelled")
            response = ApprovalResponse(
                request_id=request.id,
                status=ApprovalStatus.CANCELLED,
                approver="system",
                reason="Request was cancelled",
                response_time_seconds=time.time() - start_time
            )
            await self._update_statistics(request, response, time.time() - start_time)
            raise ApprovalTimeoutError(request.id, request.timeout_seconds)
            
        finally:
            # Always cleanup resources
            await self._cleanup_request(request.id)
    
    async def respond_to_approval(
        self, 
        request_id: str, 
        status: ApprovalStatus,
        approver_id: str,
        reason: Optional[str] = None,
        modified_arguments: Optional[Dict[str, Any]] = None
    ) -> bool:
        """
        Respond to an approval request.
        
        Args:
            request_id: ID of the approval request
            status: Approval status (approved/denied) 
            approver_id: ID of the user providing the response
            reason: Optional reason for the decision
            modified_arguments: Optional modified tool arguments
            
        Returns:
            True if response was processed successfully
            
        Raises:
            ApprovalNotFoundError: If request not found
            ApprovalPermissionError: If user lacks permission
        """
        if request_id not in self.response_futures:
            raise ApprovalNotFoundError(request_id)
        
        request = self.pending_requests.get(request_id)
        if not request:
            raise ApprovalNotFoundError(request_id)
        
        # Validate approver permissions
        if request.allowed_approvers and approver_id not in request.allowed_approvers:
            raise ApprovalPermissionError(approver_id, request_id)
        
        # Create response
        response = ApprovalResponse(
            request_id=request_id,
            status=status,
            approver=approver_id,
            reason=reason,
            modified_arguments=modified_arguments
        )
        
        # Complete the future
        future = self.response_futures[request_id]
        if not future.done():
            future.set_result(response)
            logger.info(f"Approval {request_id} {status.value} by {approver_id}")
        
        return True
    
    async def get_pending_approvals(
        self, 
        approver_id: Optional[str] = None,
        include_expired: bool = False
    ) -> List[ApprovalRequest]:
        """
        Get pending approval requests, optionally filtered by approver.
        
        Args:
            approver_id: Optional approver ID to filter by
            include_expired: Whether to include expired requests
            
        Returns:
            List of pending approval requests
        """
        pending = []
        
        for request in self.pending_requests.values():
            # Skip expired requests unless requested
            if not include_expired and request.is_expired():
                continue
                
            # Filter by approver if specified
            if approver_id and request.allowed_approvers:
                if approver_id not in request.allowed_approvers:
                    continue
            
            pending.append(request)
        
        # Sort by timestamp (newest first)
        pending.sort(key=lambda r: r.timestamp, reverse=True)
        return pending
    
    async def cancel_approval(
        self, 
        request_id: str, 
        reason: str = "Cancelled by user",
        canceller_id: str = "system"
    ) -> bool:
        """
        Cancel a pending approval request.
        
        Args:
            request_id: ID of the request to cancel
            reason: Cancellation reason
            canceller_id: ID of who cancelled it
            
        Returns:
            True if cancellation was successful
        """
        if request_id not in self.response_futures:
            return False
        
        future = self.response_futures[request_id]
        if not future.done():
            response = ApprovalResponse(
                request_id=request_id,
                status=ApprovalStatus.CANCELLED,
                approver=canceller_id,
                reason=reason
            )
            future.set_result(response)
            logger.info(f"Approval {request_id} cancelled by {canceller_id}: {reason}")
        
        await self._cleanup_request(request_id)
        return True
    
    async def get_approval_statistics(self, tool_id: str) -> Optional[ApprovalStats]:
        """Get approval statistics for a specific tool."""
        return self.approval_stats.get(tool_id)
    
    async def get_all_statistics(self) -> Dict[str, ApprovalStats]:
        """Get approval statistics for all tools."""
        return self.approval_stats.copy()
    
    async def cleanup_expired_requests(self):
        """Clean up expired approval requests."""
        expired_ids = [
            req_id for req_id, req in self.pending_requests.items()
            if req.is_expired()
        ]
        
        for request_id in expired_ids:
            await self.cancel_approval(request_id, "Request expired")
            
        if expired_ids:
            logger.info(f"Cleaned up {len(expired_ids)} expired approval requests")
    
    async def _should_auto_approve(
        self, 
        request: ApprovalRequest, 
        config: ApprovalConfig
    ) -> bool:
        """Check if a request should be auto-approved based on history."""
        if config.auto_approve_after_success <= 0:
            return False
            
        tool_id = request.tool_id
        
        # Check cache first
        if tool_id in self.auto_approval_cache:
            return True
        
        # Check statistics
        stats = self.approval_stats.get(tool_id)
        if not stats:
            return False
        
        # Auto-approve if tool meets success criteria
        if stats.should_auto_approve(
            min_requests=config.auto_approve_after_success,
            min_success_rate=0.95
        ):
            self.auto_approval_cache.add(tool_id)
            logger.info(f"Tool {request.tool_name} added to auto-approval cache")
            return True
        
        return False
    
    async def _handle_request_timeout(self, request_id: str, timeout_seconds: int):
        """Handle timeout for an approval request."""
        try:
            await asyncio.sleep(timeout_seconds)
            
            # Check if request is still pending
            if request_id in self.response_futures:
                future = self.response_futures[request_id]
                if not future.done():
                    request = self.pending_requests.get(request_id)
                    
                    # Handle escalation if configured
                    if request and hasattr(request, 'escalate_on_timeout'):
                        logger.info(f"Escalating timed-out approval {request_id}")
                        # TODO: Implement escalation logic
                    
                    # Timeout the request
                    response = ApprovalResponse(
                        request_id=request_id,
                        status=ApprovalStatus.TIMEOUT,
                        approver="system",
                        reason=f"Request timed out after {timeout_seconds} seconds"
                    )
                    future.set_result(response)
                    
                    logger.warning(f"Approval {request_id} timed out after {timeout_seconds}s")
        
        except asyncio.CancelledError:
            # Timeout was cancelled (request was processed)
            logger.debug(f"Timeout task for {request_id} was cancelled")
    
    async def _store_request_in_redis(self, request: ApprovalRequest):
        """Store approval request in Redis for persistence."""
        if not self.redis:
            return
            
        try:
            await self.redis.setex(
                f"approval:request:{request.id}",
                request.timeout_seconds + 60,  # Extra buffer
                request.model_dump_json()
            )
            logger.debug(f"Stored approval request {request.id} in Redis")
        except Exception as e:
            logger.warning(f"Failed to store approval request in Redis: {e}")
    
    async def _update_statistics(
        self, 
        request: ApprovalRequest, 
        response: ApprovalResponse,
        response_time: float
    ):
        """Update approval statistics for a tool."""
        tool_id = request.tool_id
        
        # Initialize stats if needed
        if tool_id not in self.approval_stats:
            self.approval_stats[tool_id] = ApprovalStats(
                tool_id=tool_id,
                tool_name=request.tool_name,
                first_request=request.timestamp
            )
        
        stats = self.approval_stats[tool_id]
        stats.total_requests += 1
        stats.last_request = request.timestamp
        
        # Update counters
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
        
        # Update average response time
        if response_time > 0:
            total_time = stats.avg_response_time * (stats.total_requests - 1) + response_time
            stats.avg_response_time = total_time / stats.total_requests
        
        # Update success rate
        stats.success_rate = stats.calculate_success_rate()
        
        # Remove from auto-approval cache if success rate drops
        if stats.success_rate < 0.9 and tool_id in self.auto_approval_cache:
            self.auto_approval_cache.remove(tool_id)
            logger.info(f"Removed {request.tool_name} from auto-approval cache (success rate: {stats.success_rate:.2f})")
    
    async def _cleanup_request(self, request_id: str):
        """Clean up resources for a completed request."""
        # Remove from pending requests
        self.pending_requests.pop(request_id, None)
        
        # Remove response future
        self.response_futures.pop(request_id, None)
        
        # Cancel and remove timeout task
        timeout_task = self.timeout_tasks.pop(request_id, None)
        if timeout_task and not timeout_task.done():
            timeout_task.cancel()
        
        # Clean up Redis if available
        if self.redis:
            try:
                await self.redis.delete(f"approval:request:{request_id}")
            except Exception as e:
                logger.warning(f"Failed to clean up Redis entry for {request_id}: {e}")
        
        logger.debug(f"Cleaned up resources for approval request {request_id}")


# Global approval manager instance
_approval_manager: Optional[ApprovalManager] = None


def get_approval_manager() -> ApprovalManager:
    """Get the global approval manager instance."""
    global _approval_manager
    if _approval_manager is None:
        _approval_manager = ApprovalManager()
    return _approval_manager


def set_approval_manager(manager: ApprovalManager):
    """Set the global approval manager instance."""
    global _approval_manager
    _approval_manager = manager


async def cleanup_expired_approvals():
    """Convenience function to cleanup expired approvals."""
    manager = get_approval_manager()
    await manager.cleanup_expired_requests()