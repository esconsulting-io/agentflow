"""Typed extension contract for workflow-event transports."""

from __future__ import annotations

from agentflow_core.plugins.workflow_events import (
    DuplicateWorkflowEventProviderError,
    WorkflowEventProvider,
    WorkflowEventProviderError,
    WorkflowEventProviderRegistry,
    WorkflowEventProviderUnavailableError,
    require_workflow_event_provider,
    workflow_event_provider_registry,
)


def register_workflow_event_provider(provider: WorkflowEventProvider) -> None:
    """Register the installation's workflow-event transport."""
    workflow_event_provider_registry.register(provider)


__all__ = [
    "DuplicateWorkflowEventProviderError",
    "WorkflowEventProvider",
    "WorkflowEventProviderError",
    "WorkflowEventProviderRegistry",
    "WorkflowEventProviderUnavailableError",
    "register_workflow_event_provider",
    "require_workflow_event_provider",
]
