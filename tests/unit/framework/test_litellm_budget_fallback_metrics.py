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
async def test_budget_reservation_no_redis_emits_fallback_metric(monkeypatch):
    calls = _capture_fallback_metrics(monkeypatch)
    monkeypatch.setattr(litellm_service, "REDIS_URL", None)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: None)
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", {})

    await litellm_service._reserve_budget_amount(
        litellm_service._budget_key("tenant-a"),
        cap=10.0,
        recorded_spend=1.0,
    )

    assert calls == [
        (
            "llm_budget.inmemory_fallback",
            ["operation:reserve_budget", "reason:no_redis"],
        )
    ]


@pytest.mark.asyncio
async def test_budget_reservation_configured_redis_without_client_emits_redis_error(monkeypatch):
    calls = _capture_fallback_metrics(monkeypatch)
    monkeypatch.setattr(litellm_service, "REDIS_URL", "redis://cache.example:6379/0")
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: None)
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", {})

    await litellm_service._reserve_budget_amount(
        litellm_service._budget_key("tenant-a"),
        cap=10.0,
        recorded_spend=1.0,
    )

    assert calls == [
        (
            "llm_budget.inmemory_fallback",
            ["operation:reserve_budget", "reason:redis_error"],
        )
    ]
