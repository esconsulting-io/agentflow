"""
Approval Models

This module defines the data models for the human approval system in tool calling.
"""

import uuid
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Union
from pydantic import BaseModel, Field

from .executable import EventType


class ApprovalConfig(BaseModel):
    """Configuration for tool approval requirements."""
    
    enabled: bool = True
    timeout: int = 300  # seconds
    
    class Config:
        frozen = True


class ApprovalRequest(BaseModel):
    """A request for human approval of a tool call."""
    
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tool_id: str
    tool_name: str
    arguments: Dict[str, Any]
    context: Dict[str, Any]
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    timeout: int = 300
    conversation_id: Optional[str] = None
    user_id: Optional[str] = None
    agent_name: Optional[str] = None
    call_id: Optional[str] = None
    
    # Optional list of specific approvers allowed to act on this request
    approvers: Optional[List[str]] = None
    
    # Bypass information (not accessible to agents)
    bypass_reason: Optional[str] = Field(default=None)
    bypass_source: Optional[str] = Field(default=None)
    
    class Config:
        validate_by_name = True
        
    def is_bypassed(self) -> bool:
        """Check if this request has been bypassed."""
        return self.bypass_reason is not None


class ApprovalResponse(BaseModel):
    """Response to an approval request."""
    
    request_id: str
    status: Literal["approved", "denied", "timeout", "bypassed"]
    approver: str
    timestamp: datetime = Field(default_factory=datetime.utcnow)


class ApprovalContext(BaseModel):
    """Context information for approval decisions."""
    
    conversation_id: Optional[str] = None
    user_id: Optional[str] = None
    agent_name: Optional[str] = None
    session_id: Optional[str] = None
    environment: Optional[str] = None  # "notebook", "api", "ui", etc.
    risk_level: Optional[str] = None  # "low", "medium", "high"
    
    # Bypass configuration (not accessible to agents directly)
    force_bypass: bool = False  # System-level bypass
    bypass_interactive_check: bool = False  # Bypass for non-interactive environments
    
    def should_bypass_approval(self) -> bool:
        """Determine if approval should be bypassed based on context."""
        # Check global bypass environment variable first
        import os
        if os.environ.get("AGENTFLOW_BYPASS_APPROVAL", "").lower() == "true":
            return True
            
        if self.force_bypass:
            return True
            
        # Auto-bypass for non-interactive environments if configured
        if self.bypass_interactive_check and self.environment in ["notebook", "script", "test"]:
            return True
            
        return False


class ApprovalStats(BaseModel):
    """Statistics for approval tracking."""
    
    tool_id: str
    tool_name: str
    total_requests: int = 0
    approved_count: int = 0
    denied_count: int = 0
    timeout_count: int = 0
    bypassed_count: int = 0


# Event types for approval workflow
class ApprovalEventType:
    """Extended event types for approval workflow."""
    
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_APPROVED = "approval_approved"
    APPROVAL_DENIED = "approval_denied"
    APPROVAL_TIMEOUT = "approval_timeout"
    APPROVAL_BYPASSED = "approval_bypassed"


class ApprovalRequestEvent(BaseModel):
    """Event data for approval requests."""
    
    request_id: str
    tool_id: str
    tool_name: str
    arguments: Dict[str, Any]
    timeout: int
    conversation_id: Optional[str] = None
    call_id: Optional[str] = None


class ApprovalResponseEvent(BaseModel):
    """Event data for approval responses."""
    
    request_id: str
    status: str
    approver: str
    response_time: float  # seconds since request