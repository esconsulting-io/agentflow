"""Catalog caching bounds remote reads."""

import asyncio
from typing import Any

import pytest

from framework.context.tool_context import clear_context
from framework.extensions.workflow_events import (
    WorkflowEventWaitCancellation,
    WorkflowEventWaitHandle,
    WorkflowEventWaitRequest,
    workflow_event_provider_registry,
)
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.workflows import events


class _Provider:
    def __init__(self) -> None:
        self.reads = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def fetch_event_catalog(self, *, tool_name: str) -> dict[str, Any]:
        self.reads += 1
        self.started.set()
        await self.release.wait()
        return {"journeyEventCatalog": {"sources": []}}

    async def start_external_wait(self, request: WorkflowEventWaitRequest) -> WorkflowEventWaitHandle:
        raise AssertionError("catalog reads never start waits")

    async def cancel_external_wait(self, request: WorkflowEventWaitCancellation) -> None:
        raise AssertionError("catalog reads never cancel waits")


@pytest.fixture
def event_provider(monkeypatch: pytest.MonkeyPatch):
    previous = workflow_event_provider_registry.snapshot()
    provider = _Provider()
    workflow_event_provider_registry.restore(provider)
    monkeypatch.setattr(events._catalog, "entry", None)
    monkeypatch.setattr(events, "_catalog_lock", asyncio.Lock())
    clear_context()
    set_full_context_fixture(None, "event-cache-test", canonical_test_user_id("event-reader"))
    try:
        yield provider
    finally:
        clear_context()
        workflow_event_provider_registry.restore(previous)


@pytest.mark.parametrize("readers", [1, 10])
async def test_catalog_reads_single_flight_and_expire(event_provider, monkeypatch, readers) -> None:
    clock = [100.0]
    monkeypatch.setattr(events, "monotonic", lambda: clock[0])
    pending = [
        asyncio.create_task(
            events.load_workflow_event_catalog(
                "automation" if index % 2 else "goal_wait", tool_name="search_workflow_events"
            )
        )
        for index in range(readers)
    ]
    await event_provider.started.wait()
    event_provider.release.set()
    assert await asyncio.gather(*pending) == [{"event_ids": [], "events": []}] * readers
    assert event_provider.reads == 1

    clock[0] += 60
    assert await events.load_workflow_event_catalog("goal_wait", tool_name="wait_until") == {
        "event_ids": [],
        "events": [],
    }
    assert event_provider.reads == 2
