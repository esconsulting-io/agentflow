from __future__ import annotations

import asyncio

import pytest

from framework.billing import usage_recording


@pytest.fixture(autouse=True)
def _reset_accounting_semaphores(monkeypatch):
    usage_recording._ACCOUNTING_DB_SEMAPHORES.clear()
    monkeypatch.setattr(usage_recording, "DEFAULT_LLM_ACCOUNTING_DB_CONCURRENCY", 2)
    yield
    usage_recording._ACCOUNTING_DB_SEMAPHORES.clear()


async def test_usage_outbox_writes_are_bounded_per_tenant(monkeypatch):
    active = 0
    maximum_active = 0
    saturated = asyncio.Event()
    release = asyncio.Event()

    async def fake_enqueue_outbox(handler_name: str, payload: dict) -> str:
        nonlocal active, maximum_active
        assert handler_name == usage_recording.HANDLER_RECORD_LLM_USAGE
        assert payload["tenant_name"] == "tenant-a"
        active += 1
        maximum_active = max(maximum_active, active)
        if active == 2:
            saturated.set()
        await release.wait()
        active -= 1
        return "outbox-id"

    monkeypatch.setattr(usage_recording, "enqueue_outbox", fake_enqueue_outbox)
    payload = {"tenant_name": "tenant-a", "total_cost_usd": 0.0}
    tasks = [
        asyncio.create_task(
            usage_recording._enqueue_llm_usage_event_payload(
                tenant_id="tenant-a",
                model="openai/gpt-5.4-mini",
                payload=dict(payload),
            )
        )
        for _ in range(20)
    ]
    await asyncio.wait_for(saturated.wait(), timeout=1)
    assert maximum_active == 2
    release.set()

    assert await asyncio.gather(*tasks) == [True] * 20
    assert maximum_active == 2
