from __future__ import annotations

import pytest

from framework.extensions.contracts import ExtensionContributionError
from framework.extensions.workflow_events import (
    DuplicateWorkflowEventProviderError,
    WorkflowEventProviderRegistry,
    WorkflowEventProviderUnavailableError,
    WorkflowEventWaitCancellation,
    WorkflowEventWaitHandle,
    WorkflowEventWaitRequest,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Provider:
    async def fetch_event_catalog(self, *, tool_name: str) -> dict[str, object]:
        return {"journeyEventCatalog": {"sources": [], "tool_name": tool_name}}

    async def start_external_wait(self, request: WorkflowEventWaitRequest) -> WorkflowEventWaitHandle:
        return WorkflowEventWaitHandle(workflow_id=request.continuation_id, workflow_run_id=request.idempotency_key)

    async def cancel_external_wait(self, request: WorkflowEventWaitCancellation) -> None:
        return None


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
