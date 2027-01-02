"""Inbox errors expose static messages safe for both JSON and MCP clients."""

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
    code: str
    status_code: int
    message: str

    def __init__(self) -> None:
        super().__init__(self.message)


class DecisionNotFound(DecisionError):
    code = "decision_request_not_found"
    status_code = 404
    message = "Decision not found."


class DecisionConflict(DecisionError):
    code = "decision_request_conflict"
    status_code = 409
    message = "The decision is already closed or this key was used for a different request."


class DecisionInvalid(DecisionError):
    code = "decision_request_invalid"
    status_code = 400
    message = "Invalid decision request."


class DecisionLimitExceeded(DecisionError):
    code = "decision_request_limit_exceeded"
    status_code = 429
    message = "Decision request limit reached."


class DecisionForbidden(DecisionError):
    code = "decision_request_forbidden"
    status_code = 403
    message = "This inbox requires a signed-in user."


class DecisionInboxDisabled(DecisionError):
    code = "decision_inbox_disabled"
    status_code = 404
    message = "Decision inbox unavailable."
