from __future__ import annotations

import asyncio

import pytest

from framework.llm import litellm_service

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _reset_accounting_semaphores(monkeypatch):
    litellm_service._ACCOUNTING_DB_SEMAPHORES.clear()
    monkeypatch.setattr(litellm_service, "DEFAULT_LLM_ACCOUNTING_DB_CONCURRENCY", 2)
    yield
    litellm_service._ACCOUNTING_DB_SEMAPHORES.clear()


@pytest.mark.asyncio
async def test_monthly_spend_reads_are_bounded_per_tenant(monkeypatch):
    active = 0
    maximum_active = 0
    saturated = asyncio.Event()
    release = asyncio.Event()

    async def fake_recorded_spend(tenant_id: str, user_id: str | None) -> tuple[float, float]:
        nonlocal active, maximum_active
        assert tenant_id == "tenant-a"
        assert user_id == "auth0|user-a"
        active += 1
        maximum_active = max(maximum_active, active)
        if active == 2:
            saturated.set()
        await release.wait()
        active -= 1
        return 0.0, 0.0

    monkeypatch.setattr(litellm_service, "_recorded_monthly_usage_spends_in_current_tenant", fake_recorded_spend)
    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: "tenant-a")

    tasks = [
        asyncio.create_task(litellm_service._recorded_monthly_usage_spends("tenant-a", "auth0|user-a"))
        for _ in range(20)
    ]
    await asyncio.wait_for(saturated.wait(), timeout=1)
    assert maximum_active == 2
    release.set()

    assert await asyncio.gather(*tasks) == [(0.0, 0.0)] * 20
    assert maximum_active == 2


@pytest.mark.asyncio
async def test_usage_outbox_writes_are_bounded_per_tenant(monkeypatch):
    active = 0
    maximum_active = 0
    saturated = asyncio.Event()
    release = asyncio.Event()

    async def fake_enqueue_outbox(handler_name: str, payload: dict) -> str:
        nonlocal active, maximum_active
        assert handler_name == litellm_service.HANDLER_RECORD_LLM_USAGE
        assert payload["tenant_name"] == "tenant-a"
        active += 1
        maximum_active = max(maximum_active, active)
        if active == 2:
            saturated.set()
        await release.wait()
        active -= 1
        return "outbox-id"

    monkeypatch.setattr(litellm_service, "enqueue_outbox", fake_enqueue_outbox)
    payload = {"tenant_name": "tenant-a", "total_cost_usd": 0.0}
    tasks = [
        asyncio.create_task(
            litellm_service._enqueue_llm_usage_event_payload(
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
