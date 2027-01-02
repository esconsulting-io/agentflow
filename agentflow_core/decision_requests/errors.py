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
    "DecisionUnavailable",
]


class DecisionError(Exception):
    code: ErrorCode
    status_code: int

    def __init__(self) -> None:
        self.message = self.code.description
        super().__init__(self.message)


class DecisionNotFound(DecisionError):
    code = ErrorCode.DECISION_REQUEST_NOT_FOUND
    status_code = 404


class DecisionConflict(DecisionError):
    code = ErrorCode.DECISION_REQUEST_CONFLICT
    status_code = 409


class DecisionInvalid(DecisionError):
    code = ErrorCode.DECISION_REQUEST_INVALID
    status_code = 400


class DecisionLimitExceeded(DecisionError):
    code = ErrorCode.DECISION_REQUEST_LIMIT_EXCEEDED
    status_code = 429


class DecisionForbidden(DecisionError):
    code = ErrorCode.DECISION_REQUEST_FORBIDDEN
    status_code = 403


class DecisionInboxDisabled(DecisionError):
    code = ErrorCode.DECISION_INBOX_DISABLED
    status_code = 404


class DecisionUnavailable(DecisionError):
    code = ErrorCode.DECISION_REQUEST_UNAVAILABLE
    status_code = 503
