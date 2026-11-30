"""Typed extension contract for workflow-event transports."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from framework.extensions.contracts import ExtensionContributionError
from framework.utils.single_provider import SingleProviderRegistry

GoalWorkflowPrimitiveType = Literal["delay", "wait_until", "wait_for_any"]


class WorkflowEventProviderError(RuntimeError):
    """Base error for workflow-event provider composition."""


class DuplicateWorkflowEventProviderError(WorkflowEventProviderError, ExtensionContributionError):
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


@runtime_checkable
class DurableWorkflowEventProvider(WorkflowEventProvider, Protocol):
    """Explicit opt-in: exact-request starts retain one identity across terminal states.

    Cancellation must durably prevent later starts of the same accepted request,
    including delayed requests whose caller lost its processing lease.
    """

    supports_durable_wait_setup: bool

    async def start_durable_external_wait(self, request: WorkflowEventWaitRequest) -> WorkflowEventWaitHandle: ...

    async def cancel_external_wait_setup(self, request: WorkflowEventWaitRequest) -> None: ...


def durable_workflow_event_provider() -> DurableWorkflowEventProvider | None:
    provider = require_workflow_event_provider()
    if getattr(provider, "supports_durable_wait_setup", False) is not True:
        return None
    if not isinstance(provider, DurableWorkflowEventProvider):
        raise WorkflowEventProviderError("Durable workflow setup capability is incomplete")
    return provider


class WorkflowEventProviderRegistry(SingleProviderRegistry[WorkflowEventProvider]):
    """Process-wide registry for the single configured workflow-event provider."""

    def _check(self, provider: object) -> None:
        if not isinstance(provider, WorkflowEventProvider):
            raise ExtensionContributionError("workflow event provider must implement WorkflowEventProvider")

    def _duplicate_error(self) -> Exception:
        return DuplicateWorkflowEventProviderError("a workflow event provider is already registered")

    def require(self) -> WorkflowEventProvider:
        provider = self.get()
        if provider is None:
            raise WorkflowEventProviderUnavailableError(
                "No workflow event provider is configured; external event waits are unavailable"
            )
        return provider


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
    "DurableWorkflowEventProvider",
    "durable_workflow_event_provider",
    "WorkflowEventProviderError",
    "WorkflowEventProviderRegistry",
    "WorkflowEventProviderUnavailableError",
    "WorkflowEventWaitCancellation",
    "WorkflowEventWaitHandle",
    "WorkflowEventWaitRequest",
    "register_workflow_event_provider",
    "require_workflow_event_provider",
]
