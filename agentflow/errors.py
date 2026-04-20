"""Typed error hierarchy for the AgentFlow SDK.

Mirrors HTTP status codes from the AgentFlow tenant API. Retry policy lives in
[agentflow/_transport.py](_transport.py).
"""

from __future__ import annotations

import httpx


class AgentFlowError(Exception):
    """Base for all SDK errors."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        response: httpx.Response | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.response = response

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.message!r}, status_code={self.status_code})"


class AuthenticationError(AgentFlowError):
    """401 — token invalid, expired, or missing."""


class PermissionDeniedError(AgentFlowError):
    """403 — token valid but lacks permission for this resource."""


class NotFoundError(AgentFlowError):
    """404 — resource not found."""


class ConflictError(AgentFlowError):
    """409 — conflicting state."""


class RateLimitError(AgentFlowError):
    """429 — rate limited; check `retry_after`."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        status_code: int | None = None,
        response: httpx.Response | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, response=response)
        self.retry_after = retry_after


class ServerError(AgentFlowError):
    """5xx — server-side error."""


__all__ = [
    "AgentFlowError",
    "AuthenticationError",
    "PermissionDeniedError",
    "NotFoundError",
    "ConflictError",
    "RateLimitError",
    "ServerError",
]
