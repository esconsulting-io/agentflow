"""Catalog caching bounds remote reads and keeps fixture replay isolated."""

import asyncio
from typing import Any

import pytest

from framework.context.tool_context import clear_context
from framework.evals.context import fixture_scope
from framework.evals.graphql_bridge import maybe_serve_fixture_graphql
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
        fixture = await maybe_serve_fixture_graphql("WorkflowEventCatalog", None, tool_name=tool_name)
        if fixture is not None:
            return fixture
        self.reads += 1
        self.started.set()
        await self.release.wait()
        return {"journeyEventCatalog": {"sources": []}}

    async def start_external_wait(self, request: WorkflowEventWaitRequest) -> WorkflowEventWaitHandle:
        raise AssertionError("catalog reads never start waits")

    async def cancel_external_wait(self, request: WorkflowEventWaitCancellation) -> None:
        raise AssertionError("catalog reads never cancel waits")


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch):
    previous = workflow_event_provider_registry.snapshot()
    provider = _Provider()
    workflow_event_provider_registry.restore(provider)
    monkeypatch.setattr(events, "_catalog_cache", None)
    monkeypatch.setattr(events, "_catalog_lock", asyncio.Lock())
    clear_context()
    set_full_context_fixture(None, "event-cache-test", canonical_test_user_id("event-reader"))
    try:
        yield provider
    finally:
        clear_context()
        workflow_event_provider_registry.restore(previous)


@pytest.mark.parametrize("readers", [1, 10])
async def test_catalog_reads_single_flight_and_expire(provider, monkeypatch, readers) -> None:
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
    await provider.started.wait()
    provider.release.set()
    assert await asyncio.gather(*pending) == [{"event_ids": [], "events": []}] * readers
    assert provider.reads == 1

    clock[0] += 60
    assert await events.load_workflow_event_catalog("goal_wait", tool_name="wait_until") == {
        "event_ids": [],
        "events": [],
    }
    assert provider.reads == 2


async def test_fixture_catalog_does_not_read_or_pollute_live_cache(provider) -> None:
    provider.release.set()
    with fixture_scope("core"):
        fixture = await events.load_workflow_event_catalog("goal_wait", tool_name="search_workflow_events")
    assert fixture["event_ids"] == ["mail.email_received"]
    fixture["events"][0]["object_types"].append("polluted")

    assert await events.load_workflow_event_catalog("goal_wait", tool_name="search_workflow_events") == {
        "event_ids": [],
        "events": [],
    }
    with fixture_scope("core"):
        replay = await events.load_workflow_event_catalog("goal_wait", tool_name="search_workflow_events")
    assert replay["events"][0]["object_types"] == ["emails"]
    assert provider.reads == 1
