from __future__ import annotations

import pytest

from agentflow_core.extensions.contracts import ExtensionContributionError
from agentflow_core.plugins.workflow_events import (
    DuplicateWorkflowEventProviderError,
    WorkflowEventProviderRegistry,
    WorkflowEventProviderUnavailableError,
)


class _Provider:
    async def fetch_event_catalog(self, *, tool_name: str) -> dict[str, object]:
        return {"journeyEventCatalog": {"sources": [], "tool_name": tool_name}}


def test_registry_exposes_one_provider_and_rejects_any_second_registration() -> None:
    registry = WorkflowEventProviderRegistry()
    provider = _Provider()

    registry.register(provider)

    assert registry.require() is provider
    with pytest.raises(DuplicateWorkflowEventProviderError, match="already registered"):
        registry.register(provider)
    with pytest.raises(DuplicateWorkflowEventProviderError, match="already registered"):
        registry.register(_Provider())


def test_registry_reports_absent_provider_explicitly() -> None:
    registry = WorkflowEventProviderRegistry()

    with pytest.raises(WorkflowEventProviderUnavailableError, match="external event waits are unavailable"):
        registry.require()


def test_registry_rejects_incomplete_provider_before_registration() -> None:
    registry = WorkflowEventProviderRegistry()

    with pytest.raises(ExtensionContributionError, match="must implement WorkflowEventProvider"):
        registry.register(object())  # type: ignore[arg-type]
