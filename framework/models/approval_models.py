"""
Enhanced Approval Models

This module defines improved data models for the user approval system in tool calling.
Includes better validation, cleaner logic, and enhanced error handling.
"""

from datetime import datetime, timedelta, timezone
from enum import Enum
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
        value = datetime.fromisoformat(value)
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
    CANCELLED = "cancelled"
    ORPHANED = "orphaned"


class ApprovalConfig(BaseModel):
    """Enhanced configuration for tool approval requirements."""

    enabled: bool = True
    timeout_seconds: int = Field(300, ge=30, le=3600)  # 30 seconds to 1 hour
    escalate_on_timeout: bool = False

    model_config = ConfigDict(frozen=True)


def validate_approval_timeout_seconds(value: Any, *, field_name: str = "approval_timeout") -> int:
    """Validate the shared persisted approval timeout contract."""
    timeout = 300 if value is None else value
    if type(timeout) is not int or timeout < 30 or timeout > 3600:
        raise ValueError(f"{field_name} must be an integer between 30 and 3600")
    return timeout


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
    escalated: bool = False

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
    modified_arguments: dict[str, Any] | None = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    # Response metadata
    response_time_seconds: float | None = None
    escalated: bool = False

    @field_validator("timestamp", mode="before")
    @classmethod
    def normalize_timestamp(cls, value):
        """Store response timestamps as timezone-aware UTC datetimes."""
        return _normalize_datetime_to_utc(value)


class ApprovalStats(BaseModel):
    """Enhanced statistics for approval tracking."""

    tool_id: str
    tool_name: str

    # Counters
    total_requests: int = 0
    approved_count: int = 0
    denied_count: int = 0
    timeout_count: int = 0
    cancelled_count: int = 0
    orphaned_count: int = 0

    # Performance metrics
    avg_response_time: float = 0.0
    success_rate: float = 0.0

    # Time tracking
    first_request: datetime | None = None
    last_request: datetime | None = None

    def calculate_success_rate(self) -> float:
        """Calculate success rate (approved / total)."""
        if self.total_requests == 0:
            return 0.0
        return self.approved_count / self.total_requests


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


class ApprovalInvalidStatusError(ApprovalError):
    """Raised when a caller tries to post a backend-owned lifecycle status as a human decision."""

    def __init__(self, status: ApprovalStatus | str):
        self.status = status
        status_value = status.value if isinstance(status, ApprovalStatus) else str(status)
        super().__init__(f"Approval responses only accept approved or denied, got '{status_value}'")


class ApprovalOrphanedError(ApprovalError):
    """Raised when a pending approval no longer has a live execution waiter."""

    def __init__(self, request_id: str):
        self.request_id = request_id
        super().__init__(
            f"Approval request '{request_id}' is orphaned; the original tool execution is no longer running"
        )
