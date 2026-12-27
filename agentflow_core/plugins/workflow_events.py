"""Typed extension contract for workflow-event transports."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from agentflow_core.exceptions import ExtensionContributionError
from agentflow_core.utils.single_provider import SingleProviderRegistry


class WorkflowEventProviderError(RuntimeError):
    """Base error for workflow-event provider composition."""


class DuplicateWorkflowEventProviderError(WorkflowEventProviderError, ExtensionContributionError):
    """Raised when more than one workflow-event provider is registered."""


class WorkflowEventProviderUnavailableError(WorkflowEventProviderError):
    """Raised when an event-backed operation has no configured provider."""


@runtime_checkable
class WorkflowEventProvider(Protocol):
    """One installation-owned transport for workflow events and waits."""

    async def fetch_event_catalog(self, *, tool_name: str) -> dict[str, object]: ...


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


def require_workflow_event_provider() -> WorkflowEventProvider:
    """Return the configured provider or fail explicitly for event-backed work."""
    return workflow_event_provider_registry.require()
