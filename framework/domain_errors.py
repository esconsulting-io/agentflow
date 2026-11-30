"""Expected domain-operation failures shared by HTTP and background consumers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from framework.exceptions import FrameworkError

if TYPE_CHECKING:
    from framework.models.core_models import ErrorInfo

DomainFailureReason = Literal[
    "invalid_request", "access_denied", "not_found", "conflict", "validation", "capacity", "unavailable"
]


class DomainOperationError(FrameworkError):
    """A closed semantic failure; transports own status codes and response envelopes."""

    def __init__(self, reason: DomainFailureReason, message: str):
        super().__init__(message)
        self.reason: DomainFailureReason = reason

    @property
    def error_type(self) -> str:
        return f"DomainOperationError.{self.reason}"

    def to_error_info(self) -> ErrorInfo:
        # Retain the semantic variant across durable error replay without guessing
        # from human-readable text or carrying HTTP attributes into the framework.
        return (
            super()
            .to_error_info()
            .model_copy(
                update={
                    "error_type": self.error_type,
                    "retryable": self.reason in {"capacity", "unavailable"},
                }
            )
        )
