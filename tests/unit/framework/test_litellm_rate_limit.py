from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import clear_context, set_auth_principal
from framework.llm import litellm_service
from framework.llm.litellm_service import (
    LLMRateLimitExceeded,
    TenantBudgetExceeded,
    _BudgetReservation,
    _BudgetReservationBundle,
    check_and_reserve_tenant_capacity,
    check_llm_rate_limit,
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


class _StatefulBudgetRedis:
    _RESERVE_MARKER = "redis.call('SET', lease_key, amount, 'EX', ttl)"
    _RELEASE_MARKER = "redis.call('SET', lease_key, 'released'"

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.calls: list[tuple[object, ...]] = []
        self.lose_responses_for: set[str] = set()

    async def eval(self, script: str, numkeys: int, *args: object):
        self.calls.append(args)
        keys = args[:numkeys]
        argv = args[numkeys:]
        is_reserve = self._RESERVE_MARKER in script
        if is_reserve:
            key, lease_key = keys
            recorded, cap, desired = (float(value) for value in argv[:3])
            existing = self.store.get(lease_key)
            if existing is not None:
                current = recorded + float(self.store.get(key, "0"))
                result = [0, str(current), "0"] if existing == "released" else [1, str(current), existing]
            else:
                current = recorded + float(self.store.get(key, "0"))
                if current >= cap:
                    result = [0, str(current), "0"]
                else:
                    amount = min(desired, cap - current)
                    self.store[lease_key] = str(amount)
                    self.store[key] = str(float(self.store.get(key, "0")) + amount)
                    result = [1, str(current + amount), str(amount)]
            if key in self.lose_responses_for:
                raise TimeoutError("mutation applied but response was lost")
            return result

        if self._RELEASE_MARKER not in script:
            raise AssertionError("unexpected budget script")
        key, lease_key = keys
        amount = self.store.get(lease_key)
        if amount is None:
            return 0
        if amount == "released":
            return 1
        current = float(self.store.get(key, "0")) - float(amount)
        if current <= 0:
            self.store.pop(key, None)
        else:
            self.store[key] = str(current)
        self.store[lease_key] = "released"
        return 1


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


def _set_recorded_spend(monkeypatch, tenant: float, user: float = 0.0) -> None:
    async def _spend(_tenant_id: str, _user_id: str | None) -> tuple[float, float]:
        return tenant, user

    monkeypatch.setattr(litellm_service, "_recorded_monthly_usage_spends", _spend)


def test_budget_reservation_keys_use_the_canonical_namespace() -> None:
    assert litellm_service._budget_key("tenant-a").startswith("budget_reservation:tenant-a:")
    assert litellm_service._user_budget_key("tenant-a", "user-a").startswith("budget_reservation:user:tenant-a:user-a:")


async def test_recorded_spend_lookup_failure_fails_closed(monkeypatch):
    async def fail_lookup(_tenant_id: str, _user_id: str | None) -> tuple[float, float]:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(litellm_service, "_recorded_monthly_usage_spends_in_current_tenant", fail_lookup)

    with pytest.raises(RuntimeError, match="refusing budget enforcement"):
        await litellm_service._recorded_monthly_usage_spends("tenant-a", "user-a")


async def test_preflight_uses_authenticated_user_id(monkeypatch):
    captured: dict[str, str | None] = {}

    async def reserve(tenant_id: str, user_id: str | None, **_kwargs):
        captured["user_id"] = user_id
        return _BudgetReservationBundle()

    async def rate_limit(tenant_id: str | None, user_id: str | None, context=None):  # noqa: ARG001
        captured["rate_limit_user_id"] = user_id

    set_auth_principal(authenticated_principal_fixture(user_id="auth0|subject-user", tenant_name="tenant-a"))
    monkeypatch.setattr(litellm_service, "_reserve_tenant_and_user_budget", reserve)
    monkeypatch.setattr(litellm_service, "_check_llm_rate_limit_for_user", rate_limit)

    await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id="stale-user"))

    expected = canonical_test_user_id("auth0|subject-user")
    assert captured == {"user_id": expected, "rate_limit_user_id": expected}


async def test_rate_limit_blocks_and_rolls_back_user_capacity(monkeypatch):
    redis = _RateLimitRedis()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 1)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 2)

    await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))
    with pytest.raises(LLMRateLimitExceeded) as exc_info:
        await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))

    assert exc_info.value.scope == "tenant"
    with pytest.raises(LLMRateLimitExceeded):
        await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id="auth0|bob"))


async def test_tenant_budget_rejection_does_not_consume_rate_limit(monkeypatch):
    redis = _StatefulBudgetRedis()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 5)
    _set_recorded_spend(monkeypatch, tenant=50.0)

    async def user_cap(_tenant_id: str, _user_id: str) -> float:
        return 10.0

    monkeypatch.setattr(litellm_service, "_user_budget_cap", user_cap)
    rate_limit = AsyncMock()
    monkeypatch.setattr(litellm_service, "_check_llm_rate_limit_for_user", rate_limit)

    async def cap(_tenant_id: str) -> float:
        return 10.0

    monkeypatch.setattr(litellm_service, "_tenant_budget_cap", cap)
    with pytest.raises(TenantBudgetExceeded):
        await check_and_reserve_tenant_capacity("tenant-a")

    rate_limit.assert_not_awaited()


async def test_governance_does_not_release_an_empty_bundle(monkeypatch):
    budget = AsyncMock(return_value=_BudgetReservationBundle())
    release = AsyncMock()
    monkeypatch.setattr(litellm_service, "check_and_reserve_tenant_capacity", budget)
    monkeypatch.setattr(
        litellm_service,
        "resolve_tenant_litellm_credentials",
        AsyncMock(side_effect=RuntimeError("no key")),
    )

    with pytest.raises(RuntimeError, match="no key"):
        await litellm_service._resolve_litellm_credentials_with_governance(
            "tenant-a", context=None, target_model="openai/gpt-5.4"
        )
    release.assert_not_awaited()


async def test_budget_release_uses_the_explicit_bundle_only(monkeypatch):
    release = AsyncMock(return_value=True)
    monkeypatch.setattr(litellm_service, "_release_budget_reservation", release)
    bundle = _BudgetReservationBundle(
        tenant=_BudgetReservation(key="tenant-key", amount=1.0),
        user=_BudgetReservation(key="user-key", amount=1.0),
    )

    assert await litellm_service._release_budget_reservation_bundle(bundle)
    assert release.await_count == 2


async def test_redis_reservation_retries_same_lease_after_lost_response(monkeypatch):
    redis = _StatefulBudgetRedis()
    key = litellm_service._budget_key("tenant-a")
    redis.lose_responses_for.add(key)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)

    with pytest.raises(RuntimeError, match="Redis budget reservation failed"):
        await litellm_service._reserve_budget_amount(key, cap=100.0, recorded_spend=0.0, reservation_id="request-1")

    assert len(redis.calls) == 3
    assert float(redis.store[key]) == 1.0


async def test_budget_requires_shared_redis(monkeypatch):
    with pytest.raises(litellm_service.BudgetEnforcementUnavailable, match="REDIS_URL"):
        await litellm_service._reserve_budget_amount(
            litellm_service._budget_key("tenant-a"), cap=100.0, recorded_spend=0.0
        )


async def test_configured_rate_limit_requires_shared_redis(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 1)
    with pytest.raises(litellm_service.BudgetEnforcementUnavailable, match="REDIS_URL"):
        await check_llm_rate_limit("tenant-a")


def _prepare_stream_span(response_metadata: dict, name: str) -> dict:
    spans = response_metadata["_trace_diagnostics"]["prepare_model_stream"]["spans"]
    matches = [span for span in spans if span["name"] == name]
    assert len(matches) == 1, f"expected exactly one {name!r} span, got {[span['name'] for span in spans]}"
    return matches[0]


async def test_rate_limit_reservation_is_traced_on_both_the_admit_and_the_block_path(monkeypatch):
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
    monkeypatch.setattr(
        litellm_service,
        "_reserve_tenant_and_user_budget",
        AsyncMock(return_value=_BudgetReservationBundle()),
    )

    admitted: dict = {}
    await check_and_reserve_tenant_capacity("tenant-a", response_metadata=admitted)

    admitted_span = _prepare_stream_span(admitted, "rate_limit_reservation")
    assert admitted_span["input"]["tenant_limit_enabled"] is True
    assert admitted_span["result"]["reserved"] is True
    assert admitted_span["success"] is True
    assert admitted_span["duration_ms"] >= 0
    release_span = _prepare_stream_span(admitted, "release_budget_reservation")
    assert release_span["success"] is True
    assert release_span["duration_ms"] >= 0

    # Second request in the same window exceeds the tenant's RPM of 1.
    blocked: dict = {}
    with pytest.raises(LLMRateLimitExceeded):
        await check_and_reserve_tenant_capacity("tenant-a", response_metadata=blocked)

    blocked_span = _prepare_stream_span(blocked, "rate_limit_reservation")
    assert blocked_span["success"] is False
    assert blocked_span["error_type"] == "LLMRateLimitExceeded"
    assert blocked_span["result"] == {}
    release_span = _prepare_stream_span(blocked, "release_budget_reservation")
    assert release_span["success"] is True
    assert release_span["duration_ms"] >= 0
