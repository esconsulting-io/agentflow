import pytest

from framework.llm import litellm_service

pytestmark = pytest.mark.unit


def _capture_fallback_metrics(monkeypatch):
    calls = []

    def safe_increment(metric_name: str, *, tags: list[str] | None = None, **_kwargs) -> None:
        calls.append((metric_name, tags or []))

    monkeypatch.setattr("framework.observability.metrics.safe_increment", safe_increment)
    return calls


@pytest.mark.asyncio
async def test_get_tenant_spend_no_redis_emits_fallback_metric(monkeypatch):
    calls = _capture_fallback_metrics(monkeypatch)
    monkeypatch.setattr(litellm_service, "REDIS_URL", None)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: None)

    await litellm_service.get_tenant_spend("tenant-a")

    assert calls == [
        (
            "llm_budget.inmemory_fallback",
            ["operation:get_tenant_spend", "reason:no_redis"],
        )
    ]


@pytest.mark.asyncio
async def test_get_tenant_spend_redis_error_emits_fallback_metric(monkeypatch):
    class BrokenRedis:
        async def get(self, _key):
            raise RuntimeError("redis down")

    calls = _capture_fallback_metrics(monkeypatch)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: BrokenRedis())

    await litellm_service.get_tenant_spend("tenant-a")

    assert calls == [
        (
            "llm_budget.inmemory_fallback",
            ["operation:get_tenant_spend", "reason:redis_error"],
        )
    ]


@pytest.mark.asyncio
async def test_get_tenant_spend_configured_redis_without_client_emits_redis_error(monkeypatch):
    calls = _capture_fallback_metrics(monkeypatch)
    monkeypatch.setattr(litellm_service, "REDIS_URL", "redis://cache.example:6379/0")
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: None)

    await litellm_service.get_tenant_spend("tenant-a")

    assert calls == [
        (
            "llm_budget.inmemory_fallback",
            ["operation:get_tenant_spend", "reason:redis_error"],
        )
    ]
