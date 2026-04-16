"""
Enhanced Approval Models

This module defines improved data models for the user approval system in tool calling.
Includes better validation, cleaner logic, and enhanced error handling.
"""

from datetime import datetime, timedelta, timezone
from enum import Enum
import os
from typing import Any
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def _normalize_datetime_to_utc(value: Any) -> Any:
    """Normalize datetime-like values to timezone-aware UTC datetimes."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return value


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


class ApprovalConfig(BaseModel):
    """Enhanced configuration for tool approval requirements."""

    enabled: bool = True
    timeout_seconds: int = Field(300, ge=30, le=3600)  # 30 seconds to 1 hour
    auto_approve_after_success: int = Field(0, ge=0)  # Auto-approve after N successful runs
    escalate_on_timeout: bool = False

    model_config = ConfigDict(frozen=True)

    @field_validator("timeout_seconds")
    @classmethod
    def validate_timeout(cls, v):
        """Ensure reasonable timeout values."""
        if v < 30:
            raise ValueError("Timeout must be at least 30 seconds")
        if v > 3600:
            raise ValueError("Timeout cannot exceed 1 hour")
        return v


class ApprovalRequest(BaseModel):
    """Enhanced request for user approval of a tool call."""

    # Core identifiers
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tool_id: str
    tool_name: str

    # Request details
    arguments: dict[str, Any]
    description: str | None = None
    status: ApprovalStatus = ApprovalStatus.PENDING

    # Context information
    conversation_id: str | None = None
    user_id: str | None = None
    agent_name: str | None = None
    call_id: str | None = None
    session_id: str | None = None

    # Timing
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    timeout_seconds: int = 300
    expires_at: datetime | None = None

    # Internal flags (not exposed to UI) - using private fields
    bypass_reason_internal: str | None = Field(None, alias="bypass_reason")
    bypass_source_internal: str | None = Field(None, alias="bypass_source")
    auto_bypass_internal: bool = Field(False, alias="auto_bypass")

    model_config = ConfigDict(validate_by_name=True)

    @field_validator("timestamp", "expires_at", mode="before")
    @classmethod
    def normalize_datetimes(cls, value):
        """Store approval timestamps as timezone-aware UTC datetimes."""
        return _normalize_datetime_to_utc(value)

    @model_validator(mode="before")
    @classmethod
    def set_expiration(cls, values):
        """Set expiration time based on timeout."""
        if isinstance(values, dict) and ("expires_at" not in values or values["expires_at"] is None):
            timestamp = _normalize_datetime_to_utc(values.get("timestamp"))
            if timestamp is None:
                timestamp = datetime.now(timezone.utc)
            timeout = values.get("timeout_seconds")
            if timeout is None:
                timeout = 300
            values["expires_at"] = timestamp + timedelta(seconds=timeout)
        return values

    def is_expired(self) -> bool:
        """Check if the request has expired."""
        return bool(self.expires_at and datetime.now(timezone.utc) > self.expires_at)

    def is_bypassed(self) -> bool:
        """Check if this request should be bypassed."""
        return bool(self.bypass_reason_internal or self.auto_bypass_internal)

    def time_remaining(self) -> int:
        """Get seconds remaining before timeout."""
        if not self.expires_at:
            return 0
        if self.is_expired():
            return 0
        remaining = (self.expires_at - datetime.now(timezone.utc)).total_seconds()
        return max(0, int(remaining))


class ApprovalResponse(BaseModel):
    """Enhanced response to an approval request."""

    request_id: str
    status: ApprovalStatus
    approver: str
    reason: str | None = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    # Response metadata
    response_time_seconds: float | None = None
    auto_approved: bool = False
    escalated: bool = False

    @field_validator("timestamp", mode="before")
    @classmethod
    def normalize_timestamp(cls, value):
        """Store response timestamps as timezone-aware UTC datetimes."""
        return _normalize_datetime_to_utc(value)


class BypassContext(BaseModel):
    """Context for determining if approval should be bypassed."""

    environment: EnvironmentType = EnvironmentType.UNKNOWN
    force_bypass: bool = False
    interactive_session: bool = True
    test_mode: bool = False

    # Environment detection hints
    user_agent: str | None = None
    session_type: str | None = None
    execution_context: str | None = None

    @classmethod
    def detect_environment(cls) -> "BypassContext":
        """Automatically detect the current environment."""
        context = cls()

        # Check environment variables
        if os.getenv("AGENTFLOW_BYPASS_APPROVAL", "").lower() == "true":
            context.force_bypass = True
            context.environment = EnvironmentType.SCRIPT
            return context

        # Detect Jupyter notebook
        try:
            if "ipykernel" in os.environ.get("JUPYTER_RUNTIME_DIR", ""):
                context.environment = EnvironmentType.NOTEBOOK
                context.interactive_session = True
        except (ValueError, TypeError, RuntimeError):
            pass

        # Detect pytest
        if "pytest" in os.environ.get("_", "") or os.getenv("PYTEST_CURRENT_TEST"):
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
        return bool(
            not self.interactive_session and self.environment in [EnvironmentType.SCRIPT, EnvironmentType.NOTEBOOK]
        )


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
    first_request: datetime | None = None
    last_request: datetime | None = None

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

    def __init__(self, request_id: str, approver: str, reason: str | None = None):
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
    """Raised when a user is not allowed to respond to an approval."""

    def __init__(self, approver_id: str, request_id: str):
        self.approver_id = approver_id
        self.request_id = request_id
        super().__init__(f"User '{approver_id}' is not authorized to respond to approval request '{request_id}'")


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
    arguments: dict[str, Any]
    timeout_seconds: int
    time_remaining: int
    conversation_id: str | None = None
    call_id: str | None = None


class ApprovalResponseEvent(BaseModel):
    """Event data for approval responses."""

    request_id: str
    status: ApprovalStatus
    approver: str
    reason: str | None = None
    response_time: float
    auto_approved: bool = False


class ApprovalContext(BaseModel):
    """Lightweight context used when evaluating approval in tool execution."""

    conversation_id: str | None = None
    user_id: str | None = None
    agent_name: str | None = None
    session_id: str | None = None
    environment: str | None = None
    force_bypass: bool = False
    bypass_interactive_check: bool = False

    def should_bypass_approval(self) -> bool:
        """Conservative default: never bypass unless explicitly forced."""
        return bool(self.force_bypass)
