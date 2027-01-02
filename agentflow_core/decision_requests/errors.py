"""Inbox errors expose static messages safe for both JSON and MCP clients."""

from agentflow_core.error_codes import ErrorCode

__all__ = [
    "DecisionConflict",
    "DecisionError",
    "DecisionForbidden",
    "DecisionInboxDisabled",
    "DecisionInvalid",
    "DecisionLimitExceeded",
    "DecisionNotFound",
]


class DecisionError(Exception):
    code: ErrorCode
    status_code: int
    message: str

    def __init__(self) -> None:
        super().__init__(self.message)


class DecisionNotFound(DecisionError):
    code = ErrorCode.DECISION_REQUEST_NOT_FOUND
    status_code = 404
    message = "Decision not found."


class DecisionConflict(DecisionError):
    code = ErrorCode.DECISION_REQUEST_CONFLICT
    status_code = 409
    message = "The decision is already closed or this key was used for a different request."


class DecisionInvalid(DecisionError):
    code = ErrorCode.DECISION_REQUEST_INVALID
    status_code = 400
    message = "Invalid decision request."


class DecisionLimitExceeded(DecisionError):
    code = ErrorCode.DECISION_REQUEST_LIMIT_EXCEEDED
    status_code = 429
    message = "Decision request limit reached."


class DecisionForbidden(DecisionError):
    code = ErrorCode.DECISION_REQUEST_FORBIDDEN
    status_code = 403
    message = "This inbox requires a signed-in user."


class DecisionInboxDisabled(DecisionError):
    code = ErrorCode.DECISION_INBOX_DISABLED
    status_code = 404
    message = "Decision inbox unavailable."
