from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import clear_context, set_auth_principal
from framework.llm import litellm_service
from framework.llm.litellm_service import (
    LLMRateLimitExceeded,
    _BudgetReservation,
    _BudgetReservationBundle,
    check_and_reserve_tenant_capacity,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit

_ALICE_USER_ID = canonical_test_user_id("auth0|alice")


@pytest.fixture(autouse=True)
def _isolate_rate_limit_state(monkeypatch):
    clear_context()
    set_auth_principal(authenticated_principal_fixture(user_id="auth0|alice", tenant_name="tenant-a"))
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: None)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 0)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 0)
    yield
    clear_context()


class _RateLimitRedis:
    def __init__(self) -> None:
        self.store: dict[str, int] = {}

    async def eval(self, _script: str, _numkeys: int, key: str, _window: int) -> int:
        self.store[key] = self.store.get(key, 0) + 1
        return self.store[key]

    async def ttl(self, _key: str) -> int:
        return 60

    async def decr(self, key: str) -> int:
        self.store[key] = self.store.get(key, 0) - 1
        return self.store[key]

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


async def test_recorded_spend_lookup_failure_fails_closed(monkeypatch):
    async def fail_lookup(_tenant_id: str, _user_id: str | None) -> tuple[float, float]:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(litellm_service, "_recorded_monthly_usage_spends_in_current_tenant", fail_lookup)

    with pytest.raises(RuntimeError, match="refusing budget enforcement"):
        await litellm_service._recorded_monthly_usage_spends("tenant-a", "user-a")


async def test_preflight_uses_authenticated_user_id(monkeypatch):
    captured: dict[str, str | None] = {}

    async def rate_limit(tenant_id: str | None, user_id: str | None, context=None):  # noqa: ARG001
        captured["rate_limit_user_id"] = user_id

    set_auth_principal(authenticated_principal_fixture(user_id="auth0|subject-user", tenant_name="tenant-a"))
    monkeypatch.setattr(litellm_service, "_check_llm_rate_limit_for_user", rate_limit)

    await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id="stale-user"))

    expected = canonical_test_user_id("auth0|subject-user")
    # Monetary admission happens at dispatch arming, not RPM preflight.
    assert captured == {"rate_limit_user_id": expected}


async def test_rate_limit_blocks_and_rolls_back_user_capacity(monkeypatch):
    redis = _RateLimitRedis()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 1)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 2)

    await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))
    with pytest.raises(LLMRateLimitExceeded) as exc_info:
        await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))

    assert exc_info.value.scope == "tenant"
    with pytest.raises(LLMRateLimitExceeded):
        await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id="auth0|bob"))


async def test_budget_release_uses_the_explicit_bundle_only(monkeypatch):
    release = AsyncMock(return_value=True)
    monkeypatch.setattr(litellm_service, "_release_budget_reservation", release)
    bundle = _BudgetReservationBundle(
        tenant=_BudgetReservation(key="tenant-key", amount=1.0),
        user=_BudgetReservation(key="user-key", amount=1.0),
    )

    assert await litellm_service._release_budget_reservation_bundle(bundle)
    assert release.await_count == 2


async def test_configured_rate_limit_requires_shared_redis(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 1)
    with pytest.raises(litellm_service.BudgetEnforcementUnavailable, match="REDIS_URL"):
        await check_and_reserve_tenant_capacity("tenant-a")


def _prepare_stream_span(response_metadata: dict, name: str) -> dict:
    spans = response_metadata["_trace_diagnostics"]["prepare_model_stream"]["spans"]
    matches = [span for span in spans if span["name"] == name]
    assert len(matches) == 1, f"expected exactly one {name!r} span, got {[span['name'] for span in spans]}"
    return matches[0]


async def test_rate_limit_reservation_trace_survives_admit_and_block(monkeypatch):
    """``rate_limit_reservation`` is a contention probe: it reads 0ms whenever
    no limit is configured (``_check_llm_rate_limit_for_user`` returns without
    touching Redis), and it is the only per-request record of how long the
    shared RPM allocation took to acquire once a limit *is* configured. It
    therefore has to survive both outcomes — admitted and rejected — because a
    probe that disappears exactly when the limiter bites is worthless.
    """
    redis = _RateLimitRedis()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 1)

    admitted: dict = {}
    await check_and_reserve_tenant_capacity("tenant-a", response_metadata=admitted)

    admitted_span = _prepare_stream_span(admitted, "rate_limit_reservation")
    assert admitted_span["input"]["tenant_limit_enabled"] is True
    assert admitted_span["result"]["reserved"] is True
    assert admitted_span["success"] is True
    assert admitted_span["duration_ms"] >= 0

    # Second request in the same window exceeds the tenant's RPM of 1.
    blocked: dict = {}
    with pytest.raises(LLMRateLimitExceeded):
        await check_and_reserve_tenant_capacity("tenant-a", response_metadata=blocked)

    blocked_span = _prepare_stream_span(blocked, "rate_limit_reservation")
    assert blocked_span["success"] is False
    assert blocked_span["error_type"] == "LLMRateLimitExceeded"
    assert blocked_span["result"] == {}
