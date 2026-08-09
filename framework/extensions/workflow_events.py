"""Typed extension contract for workflow-event transports."""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Literal, Protocol, runtime_checkable

GoalWorkflowPrimitiveType = Literal["delay", "wait_until", "wait_for_any"]


class WorkflowEventProviderError(RuntimeError):
    """Base error for workflow-event provider composition."""


class DuplicateWorkflowEventProviderError(WorkflowEventProviderError):
    """Raised when more than one workflow-event provider is registered."""


class WorkflowEventProviderUnavailableError(WorkflowEventProviderError):
    """Raised when an event-backed operation has no configured provider."""


@dataclass(frozen=True, slots=True)
class WorkflowEventWaitRequest:
    """Portable request for an extension-owned external event wait."""

    primitive: GoalWorkflowPrimitiveType
    continuation_id: str
    idempotency_key: str
    user_id: str
    summary: str
    config: dict[str, object]
    metadata: dict[str, object]


@dataclass(frozen=True, slots=True)
class WorkflowEventWaitHandle:
    """Stable identifiers returned after an external wait is armed."""

    workflow_id: str
    workflow_run_id: str


@dataclass(frozen=True, slots=True)
class WorkflowEventWaitCancellation:
    """Portable request to cancel an armed external event wait."""

    workflow_run_id: str
    reason: str


@runtime_checkable
class WorkflowEventProvider(Protocol):
    """One installation-owned transport for workflow events and waits."""

    async def fetch_event_catalog(self, *, tool_name: str) -> dict[str, object]: ...

    async def start_external_wait(self, request: WorkflowEventWaitRequest) -> WorkflowEventWaitHandle: ...

    async def cancel_external_wait(self, request: WorkflowEventWaitCancellation) -> None: ...


class WorkflowEventProviderRegistry:
    """Process-wide registry for the single configured workflow-event provider."""

    def __init__(self) -> None:
        self._provider: WorkflowEventProvider | None = None
        self._lock = threading.RLock()

    def register(self, provider: WorkflowEventProvider) -> None:
        self._validate_provider(provider)
        with self._lock:
            if self._provider is provider:
                return
            if self._provider is not None:
                raise DuplicateWorkflowEventProviderError("a workflow event provider is already registered")
            self._provider = provider

    def register_default(self, provider: WorkflowEventProvider) -> None:
        """Install a built-in fallback only when no extension owns the capability."""
        self._validate_provider(provider)
        with self._lock:
            if self._provider is None:
                self._provider = provider

    @staticmethod
    def _validate_provider(provider: WorkflowEventProvider) -> None:
        if not isinstance(provider, WorkflowEventProvider):
            raise TypeError("workflow event provider must implement WorkflowEventProvider")

    def require(self) -> WorkflowEventProvider:
        with self._lock:
            provider = self._provider
        if provider is None:
            raise WorkflowEventProviderUnavailableError(
                "No workflow event provider is configured; external event waits are unavailable"
            )
        return provider

    def snapshot(self) -> WorkflowEventProvider | None:
        with self._lock:
            return self._provider

    def restore(self, provider: WorkflowEventProvider | None) -> None:
        with self._lock:
            self._provider = provider


workflow_event_provider_registry = WorkflowEventProviderRegistry()


def register_workflow_event_provider(provider: WorkflowEventProvider) -> None:
    """Register the installation's workflow-event transport."""
    workflow_event_provider_registry.register(provider)


def require_workflow_event_provider() -> WorkflowEventProvider:
    """Return the configured provider or fail explicitly for event-backed work."""
    return workflow_event_provider_registry.require()


__all__ = [
    "DuplicateWorkflowEventProviderError",
    "GoalWorkflowPrimitiveType",
    "WorkflowEventProvider",
    "WorkflowEventProviderError",
    "WorkflowEventProviderRegistry",
    "WorkflowEventProviderUnavailableError",
    "WorkflowEventWaitCancellation",
    "WorkflowEventWaitHandle",
    "WorkflowEventWaitRequest",
    "register_workflow_event_provider",
    "require_workflow_event_provider",
]
