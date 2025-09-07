"""
Enhanced Approval Models

This module defines improved data models for the human approval system in tool calling.
Includes better validation, cleaner logic, and enhanced error handling.
"""

import uuid
import os
from datetime import datetime, timedelta
from typing import Any, Dict, List, Literal, Optional, Union, Set
from enum import Enum
from pydantic import BaseModel, Field, field_validator, model_validator, ConfigDict

from .executable import EventType
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class ApprovalStatus(str, Enum):
    """Status types for approval requests."""
    PENDING = "pending"
    APPROVED = "approved" 
    DENIED = "denied"
    TIMEOUT = "timeout"
    BYPASSED = "bypassed"
    CANCELLED = "cancelled"


class EnvironmentType(str, Enum):
    """Environment types for bypass detection."""
    UI = "ui"
    API = "api"
    NOTEBOOK = "notebook"
    SCRIPT = "script"
    TEST = "test"
    UNKNOWN = "unknown"


class RiskLevel(str, Enum):
    """Risk levels for approval decisions."""
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ApprovalConfig(BaseModel):
    """Enhanced configuration for tool approval requirements."""
    
    enabled: bool = True
    timeout_seconds: int = Field(300, ge=30, le=3600)  # 30 seconds to 1 hour
    auto_approve_after_success: int = Field(0, ge=0)  # Auto-approve after N successful runs
    escalate_on_timeout: bool = False
    allowed_approvers: Optional[List[str]] = None
    require_reason_on_denial: bool = True
    
    model_config = ConfigDict(frozen=True)
        
    @field_validator('timeout_seconds')
    @classmethod
    def validate_timeout(cls, v):
        """Ensure reasonable timeout values."""
        if v < 30:
            raise ValueError("Timeout must be at least 30 seconds")
        if v > 3600:
            raise ValueError("Timeout cannot exceed 1 hour")
        return v


class ApprovalRequest(BaseModel):
    """Enhanced request for human approval of a tool call."""
    
    # Core identifiers
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tool_id: str
    tool_name: str
    
    # Request details
    arguments: Dict[str, Any]
    description: Optional[str] = None
    risk_level: RiskLevel = RiskLevel.MEDIUM
    
    # Context information
    conversation_id: Optional[str] = None
    user_id: Optional[str] = None
    agent_name: Optional[str] = None
    call_id: Optional[str] = None
    session_id: Optional[str] = None
    
    # Timing
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    timeout_seconds: int = 300
    expires_at: Optional[datetime] = None
    
    # Approval configuration
    allowed_approvers: Optional[List[str]] = None
    require_reason: bool = True
    
    # Internal flags (not exposed to UI) - using private fields
    bypass_reason_internal: Optional[str] = Field(None, alias="bypass_reason")
    bypass_source_internal: Optional[str] = Field(None, alias="bypass_source") 
    auto_bypass_internal: bool = Field(False, alias="auto_bypass")
    
    model_config = ConfigDict(validate_by_name=True)
        
    @model_validator(mode='before')
    @classmethod
    def set_expiration(cls, values):
        """Set expiration time based on timeout."""
        if isinstance(values, dict):
            if 'expires_at' not in values or values['expires_at'] is None:
                timestamp = values.get('timestamp', datetime.utcnow())
                timeout = values.get('timeout_seconds', 300)
                values['expires_at'] = timestamp + timedelta(seconds=timeout)
        return values
        
    def is_expired(self) -> bool:
        """Check if the request has expired."""
        return datetime.utcnow() > self.expires_at
        
    def is_bypassed(self) -> bool:
        """Check if this request should be bypassed."""
        return bool(self.bypass_reason_internal or self.auto_bypass_internal)
        
    def time_remaining(self) -> int:
        """Get seconds remaining before timeout."""
        if self.is_expired():
            return 0
        remaining = (self.expires_at - datetime.utcnow()).total_seconds()
        return max(0, int(remaining))


class ApprovalResponse(BaseModel):
    """Enhanced response to an approval request."""
    
    request_id: str
    status: ApprovalStatus
    approver: str
    reason: Optional[str] = None
    modified_arguments: Optional[Dict[str, Any]] = None
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    
    # Response metadata
    response_time_seconds: Optional[float] = None
    auto_approved: bool = False
    escalated: bool = False
    
    @field_validator('reason')
    @classmethod
    def validate_reason_for_denial(cls, v, info):
        """Require reason for denied requests."""
        if hasattr(info, 'data') and info.data and info.data.get('status') == ApprovalStatus.DENIED and not v:
            raise ValueError("Reason is required for denied approvals")
        return v


class BypassContext(BaseModel):
    """Context for determining if approval should be bypassed."""
    
    environment: EnvironmentType = EnvironmentType.UNKNOWN
    force_bypass: bool = False
    interactive_session: bool = True
    test_mode: bool = False
    
    # Environment detection hints
    user_agent: Optional[str] = None
    session_type: Optional[str] = None
    execution_context: Optional[str] = None
    
    @classmethod
    def detect_environment(cls) -> 'BypassContext':
        """Automatically detect the current environment."""
        context = cls()
        
        # Check environment variables
        if os.getenv("AGENTFLOW_BYPASS_APPROVAL", "").lower() == "true":
            context.force_bypass = True
            context.environment = EnvironmentType.SCRIPT
            return context
            
        # Detect Jupyter notebook
        try:
            if 'ipykernel' in os.environ.get('JUPYTER_RUNTIME_DIR', ''):
                context.environment = EnvironmentType.NOTEBOOK
                context.interactive_session = True
        except:
            pass
            
        # Detect pytest
        if 'pytest' in os.environ.get('_', '') or os.getenv('PYTEST_CURRENT_TEST'):
            context.environment = EnvironmentType.TEST
            context.test_mode = True
            context.force_bypass = True
            
        return context
    
    def should_bypass_approval(self) -> bool:
        """Determine if approval should be bypassed."""
        if self.force_bypass:
            return True
            
        if self.test_mode:
            return True
            
        # Auto-bypass for non-interactive environments  
        if not self.interactive_session and self.environment in [
            EnvironmentType.SCRIPT, 
            EnvironmentType.NOTEBOOK
        ]:
            return True
            
        return False


class ApprovalStats(BaseModel):
    """Enhanced statistics for approval tracking."""
    
    tool_id: str
    tool_name: str
    
    # Counters
    total_requests: int = 0
    approved_count: int = 0
    denied_count: int = 0
    timeout_count: int = 0
    bypassed_count: int = 0
    cancelled_count: int = 0
    auto_approved_count: int = 0
    
    # Performance metrics
    avg_response_time: float = 0.0
    success_rate: float = 0.0
    
    # Time tracking
    first_request: Optional[datetime] = None
    last_request: Optional[datetime] = None
    
    def calculate_success_rate(self) -> float:
        """Calculate success rate (approved + auto-approved / total)."""
        if self.total_requests == 0:
            return 0.0
        successful = self.approved_count + self.auto_approved_count
        return successful / self.total_requests
    
    def should_auto_approve(self, min_requests: int = 5, min_success_rate: float = 0.95) -> bool:
        """Determine if this tool should be auto-approved."""
        if self.total_requests < min_requests:
            return False
        return self.calculate_success_rate() >= min_success_rate


# Custom Exceptions for better error handling
class ApprovalError(Exception):
    """Base exception for approval system errors."""
    pass


class ApprovalTimeoutError(ApprovalError):
    """Raised when an approval request times out."""
    
    def __init__(self, request_id: str, timeout_seconds: int):
        self.request_id = request_id
        self.timeout_seconds = timeout_seconds
        super().__init__(f"Approval request {request_id} timed out after {timeout_seconds} seconds")


class ApprovalDeniedError(ApprovalError):
    """Raised when an approval request is denied."""
    
    def __init__(self, request_id: str, approver: str, reason: Optional[str] = None):
        self.request_id = request_id
        self.approver = approver
        self.reason = reason
        message = f"Approval request {request_id} was denied by {approver}"
        if reason:
            message += f": {reason}"
        super().__init__(message)


class ApprovalNotFoundError(ApprovalError):
    """Raised when an approval request cannot be found."""
    
    def __init__(self, request_id: str):
        self.request_id = request_id
        super().__init__(f"Approval request {request_id} not found")


class ApprovalPermissionError(ApprovalError):
    """Raised when a user lacks permission to approve a request."""
    
    def __init__(self, user_id: str, request_id: str):
        self.user_id = user_id
        self.request_id = request_id
        super().__init__(f"User {user_id} is not authorized to approve request {request_id}")


# Event types for approval workflow  
class ApprovalEventType:
    """Event types for approval workflow streaming."""
    
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_APPROVED = "approval_approved"
    APPROVAL_DENIED = "approval_denied" 
    APPROVAL_TIMEOUT = "approval_timeout"
    APPROVAL_BYPASSED = "approval_bypassed"
    APPROVAL_CANCELLED = "approval_cancelled"


class ApprovalRequestEvent(BaseModel):
    """Event data for approval requests."""
    
    request_id: str
    tool_id: str
    tool_name: str
    arguments: Dict[str, Any]
    risk_level: RiskLevel
    timeout_seconds: int
    time_remaining: int
    conversation_id: Optional[str] = None
    call_id: Optional[str] = None


class ApprovalResponseEvent(BaseModel):
    """Event data for approval responses."""
    
    request_id: str
    status: ApprovalStatus
    approver: str
    reason: Optional[str] = None
    response_time: float
    auto_approved: bool = False


class ApprovalContext(BaseModel):
    """Lightweight context used when evaluating approval in tool execution."""
    conversation_id: Optional[str] = None
    user_id: Optional[str] = None
    agent_name: Optional[str] = None
    session_id: Optional[str] = None
    environment: Optional[str] = None
    risk_level: RiskLevel = RiskLevel.MEDIUM
    force_bypass: bool = False
    bypass_interactive_check: bool = False

    def should_bypass_approval(self) -> bool:
        """Conservative default: never bypass unless explicitly forced."""
        return bool(self.force_bypass)