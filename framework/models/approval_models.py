"""
Enhanced Approval Models

This module defines improved data models for the user approval system in tool calling.
Includes better validation, cleaner logic, and enhanced error handling.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import json
from typing import Annotated, Any
import uuid

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from framework.artifacts.json_contract import canonical_json_bytes
from framework.logging.enhanced_logger import get_logger
from framework.utils.validation import is_exact_str

logger = get_logger()

# Up to 24 hours: an unattended automation run waits that long for its owner (A7).
ApprovalTimeoutSeconds = Annotated[int, Field(strict=True, ge=30, le=86400)]
_APPROVAL_TIMEOUT_ADAPTER = TypeAdapter(ApprovalTimeoutSeconds | None)


def parse_approval_datetime(value: Any) -> datetime | None:
    """Parse an approval timestamp and require an explicit timezone."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValueError("Approval timestamps must be ISO-8601 strings or datetimes")
    if value.tzinfo is None:
        raise ValueError("Approval timestamps must include a timezone")
    return value.astimezone(timezone.utc)


class ApprovalStatus(str, Enum):
    """Status types for approval requests."""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    ORPHANED = "orphaned"


class ApprovalDecisionOutcome(str, Enum):
    """Delivery state for a user decision."""

    APPLIED = "applied"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


_APPROVAL_EVIDENCE_JSON = TypeAdapter(dict[str, JsonValue])


class ToolApprovalEvidence(BaseModel):
    """Server-owned pre-approval evidence bound to one exact invocation.

    Stored only in the internal approval artifact, never in approval events or
    editable call arguments. A tool may consume it only after approval.
    """

    tenant: str
    actor_id: str
    conversation_id: str
    call_id: str
    tool_name: str
    arguments: dict[str, Any]
    value: dict[str, Any]

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    @field_validator("arguments", "value", mode="before")
    @classmethod
    def snapshot_json(cls, value: Any) -> dict[str, Any]:
        validated = _APPROVAL_EVIDENCE_JSON.validate_python(value, strict=True)
        return json.loads(canonical_json_bytes(validated))

    @field_validator("tenant", "actor_id", "conversation_id", "call_id", "tool_name")
    @classmethod
    def exact_identity(cls, value: str) -> str:
        if not is_exact_str(value):
            raise ValueError("Approval evidence identities must be exact nonempty strings")
        return value


class RequiredApproval(BaseModel):
    """A tool's ``pre_approval_check`` verdict: this one call needs the user's approval, with the card's preview.

    The tool may have no approval of its own (only some of its calls are risky, such as a Slack message to
    another organization). The call still waits for the user's decision, and neither the run's ``never`` policy
    nor an agent's approval override can waive it.
    """

    preview: dict[str, Any]
    server_evidence: dict[str, Any] | None = Field(default=None, exclude=True, repr=False)

    model_config = ConfigDict(frozen=True)


class ApprovalConfig(BaseModel):
    """Enhanced configuration for tool approval requirements."""

    enabled: bool = True
    timeout_seconds: ApprovalTimeoutSeconds | None = None
    escalate_on_timeout: bool = False
    # False: a run-scoped approval policy of "never" cannot remove this executable's approval.
    policy_overridable: bool = True

    model_config = ConfigDict(frozen=True)

    @model_validator(mode="after")
    def require_timeout_for_escalation(self) -> "ApprovalConfig":
        if self.escalate_on_timeout and self.timeout_seconds is None:
            raise ValueError("escalate_on_timeout requires timeout_seconds")
        return self


def validate_approval_timeout_seconds(value: Any, *, field_name: str = "approval_timeout") -> int | None:
    """Validate the shared persisted approval timeout contract."""
    try:
        return _APPROVAL_TIMEOUT_ADAPTER.validate_python(value, strict=True)
    except ValidationError:
        raise ValueError(f"{field_name} must be an integer between 30 and 86400") from None


class ApprovalRequest(BaseModel):
    """Enhanced request for user approval of a tool call."""

    # Core identifiers
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tool_id: str
    tool_name: str

    # Request details
    arguments: dict[str, Any]
    arguments_editable: bool = True
    server_evidence: ToolApprovalEvidence | None = Field(default=None, exclude=True, repr=False)
    description: str | None = None
    status: ApprovalStatus = ApprovalStatus.PENDING

    # Context information
    conversation_id: str | None = None
    user_id: str | None = None
    agent_name: str | None = None
    call_id: str | None = None
    # Explicit forward protocol; never inferred from an ownerless legacy approval.
    dispatch_wait_job_id: str | None = Field(default=None, exclude=True, repr=False)
    # Timing
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    timeout_seconds: ApprovalTimeoutSeconds | None = None
    expires_at: datetime | None = None
    escalated: bool = False

    model_config = ConfigDict(strict=True, validate_assignment=True)

    @field_validator("id", "tool_id", "tool_name")
    @classmethod
    def validate_required_identifiers(cls, value: str, info: ValidationInfo) -> str:
        if not is_exact_str(value):
            raise ValueError(f"{info.field_name} must be a non-empty unpadded string")
        return value

    @field_validator("conversation_id", "user_id", "agent_name", "call_id", "dispatch_wait_job_id")
    @classmethod
    def validate_optional_identifiers(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and not is_exact_str(value):
            raise ValueError(f"{info.field_name} must be null or a non-empty unpadded string")
        return value

    @field_validator("arguments", mode="before")
    @classmethod
    def validate_arguments(cls, value: Any) -> dict[str, Any]:
        if type(value) is not dict or any(type(key) is not str for key in value):
            raise TypeError("arguments must be a string-keyed JSON object")
        return value

    @field_validator("timestamp", "expires_at", mode="before")
    @classmethod
    def parse_datetimes(cls, value: Any) -> datetime | None:
        """Store approval timestamps as timezone-aware UTC datetimes."""
        return parse_approval_datetime(value)

    @model_validator(mode="after")
    def set_expiration(self) -> "ApprovalRequest":
        """Default expiration when a timed approval omits one."""
        if self.timeout_seconds is None:
            if self.expires_at is not None:
                raise ValueError("expires_at requires timeout_seconds")
            if self.escalated:
                raise ValueError("escalated approvals require timeout_seconds")
            return self
        initial_expiration = self.timestamp + timedelta(seconds=self.timeout_seconds)
        if self.expires_at is None:
            self.expires_at = initial_expiration
        return self

    def is_expired(self) -> bool:
        """Check if the request has expired."""
        return bool(self.expires_at and datetime.now(timezone.utc) > self.expires_at)

    def time_remaining(self) -> int | None:
        """Get seconds remaining before timeout."""
        if not self.expires_at:
            return None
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
    response_time_seconds: Annotated[float, Field(strict=True, ge=0)] | None = None
    escalated: bool = False

    model_config = ConfigDict(strict=True, validate_assignment=True)

    @field_validator("request_id", "approver")
    @classmethod
    def validate_exact_identifiers(cls, value: str, info: ValidationInfo) -> str:
        if not is_exact_str(value):
            raise ValueError(f"{info.field_name} must be a non-empty unpadded string")
        return value

    @field_validator("timestamp", mode="before")
    @classmethod
    def parse_timestamp(cls, value: Any) -> datetime | None:
        """Store response timestamps as timezone-aware UTC datetimes."""
        return parse_approval_datetime(value)


class ApprovalTimelineState(BaseModel):
    """Approval timing ends at a decision, deadline, or known execution end, never orphan discovery."""

    request_id: str
    status: ApprovalStatus
    requested_at: datetime
    ended_at: datetime | None = None

    @classmethod
    def from_request(
        cls, request: ApprovalRequest, status: ApprovalStatus, responded_at: datetime | None
    ) -> "ApprovalTimelineState":
        ended_at = responded_at
        if status in {ApprovalStatus.PENDING, ApprovalStatus.ORPHANED}:
            ended_at = None
        elif status == ApprovalStatus.TIMEOUT:
            ended_at = request.expires_at
        elif ended_at is not None and request.expires_at is not None:
            ended_at = min(ended_at, request.expires_at)
        return cls(request_id=request.id, status=status, requested_at=request.timestamp, ended_at=ended_at)

    @property
    def response_time_seconds(self) -> float | None:
        if self.ended_at is None:
            return None
        seconds = (self.ended_at - self.requested_at).total_seconds()
        if seconds < 0:
            logger.warning(
                "Approval end precedes its request; omitting duration",
                event="approval.invalid_timing",
                data={"request_id": self.request_id},
            )
            return None
        return seconds

    @property
    def wait_duration_ms(self) -> int | None:
        return None if self.response_time_seconds is None else round(self.response_time_seconds * 1000)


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


# Custom Exceptions for better error handling
class ApprovalError(Exception):
    """Base exception for approval system errors."""

    pass


class ApprovalTimeoutError(ApprovalError):
    """Raised when an approval request times out."""

    def __init__(self, request_id: str, timeout_seconds: int | None):
        self.request_id = request_id
        self.timeout_seconds = timeout_seconds
        message = f"Approval request {request_id} timed out"
        if timeout_seconds is not None:
            message += f" after {timeout_seconds} seconds"
        super().__init__(message)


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


class ApprovalArgumentsLockedError(ApprovalError):
    """The requested change requires a fresh tool preview and approval."""

    def __init__(self) -> None:
        super().__init__("This approval applies to the displayed arguments. Request a new preview to change them.")


class ApprovalOrphanedError(ApprovalError):
    """Raised when a pending approval no longer has a live execution waiter."""

    def __init__(self, request_id: str):
        self.request_id = request_id
        super().__init__(
            f"Approval request '{request_id}' is orphaned; the original tool execution is no longer running"
        )


@dataclass(frozen=True, slots=True)
class PendingApprovalPage:
    """Pending approvals in (escalated, timestamp, id) descending order, with the totals of every match."""

    approvals: list[ApprovalRequest]
    total: int
    expired: int
    has_more: bool = False


def pending_approval_sort_key(request: ApprovalRequest) -> tuple[bool, datetime, str]:
    """The listing order of pending approvals (sorted descending): escalated first, newest first, then id."""
    return (request.escalated, request.timestamp, request.id)
