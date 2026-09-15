from __future__ import annotations

import asyncio
from decimal import Decimal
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
    """A Redis fake that runs the two budget scripts by their KEYS/ARGV contract.

    The reservation counter is maintained by server-side ``EVAL``, so the fake
    emulates each script's effect rather than replaying a WATCH/MULTI
    transaction. ``lose_responses_for`` injects the case the retry loop exists
    for: the mutation commits but its response never arrives.
    """

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.calls: list[tuple[object, ...]] = []
        self.lose_responses_for: set[str] = set()

    async def eval(self, script: str, numkeys: int, *args: object):
        keys = [str(arg) for arg in args[:numkeys]]
        argv = [str(arg) for arg in args[numkeys:]]
        self.calls.append(tuple(keys))
        result = self._reserve(keys, argv) if len(argv) == 4 else self._release(keys, argv)
        if keys[0] in self.lose_responses_for:
            self.lose_responses_for.remove(keys[0])
            raise TimeoutError("mutation applied but response was lost")
        return result

    def _reserve(self, keys: list[str], argv: list[str]) -> list[object]:
        key, lease_key = keys
        recorded, cap, desired, _ttl = (float(value) for value in argv)
        existing = self.store.get(lease_key)
        if existing is not None:
            current = recorded + float(self.store.get(key, "0"))
            if existing == "released":
                return [0, repr(current), "0"]
            return [1, repr(current), existing]
        reservation_current = float(self.store.get(key, "0"))
        current = recorded + reservation_current
        if current >= cap:
            return [0, repr(current), "0"]
        amount = max(min(desired, cap - current), 0.0)
        if amount > 0:
            self.store[lease_key] = repr(amount)
            reservation_current += amount
            self.store[key] = repr(reservation_current)
            current = recorded + reservation_current
        return [1, repr(current), repr(amount)]

    def _release(self, keys: list[str], argv: list[str]) -> int:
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
            self.store[key] = repr(current)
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
    # Monetary admission now happens at dispatch arming, not RPM preflight.
    assert captured == {"rate_limit_user_id": expected}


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


async def test_legacy_budget_helper_rejection_does_not_consume_rate_limit(monkeypatch):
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
        await litellm_service._reserve_tenant_and_user_budget("tenant-a", None)

    rate_limit.assert_not_awaited()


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
    """A lost response must not double-reserve: the retry reuses the same lease."""
    redis = _StatefulBudgetRedis()
    key = litellm_service._budget_key("tenant-a")
    redis.lose_responses_for.add(key)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)

    accepted, current, amount = await litellm_service._reserve_budget_amount(
        key,
        cap=Decimal("100"),
        recorded_spend=Decimal(0),
        reservation_id="request-1",
    )

    assert accepted is True
    assert current == Decimal("1.0")
    assert amount == Decimal("1.0")
    # One reservation, not two: the retry read back the lease it already wrote.
    assert Decimal(redis.store[key]) == Decimal("1.0")


async def test_reserve_and_release_round_trip_through_one_script_each(monkeypatch):
    """Reserve and release are each a single atomic script, with no retry loop.

    A WATCH/MULTI transaction could only retry around a concurrent writer; the
    server-side script cannot interleave with one at all, so a contended
    reservation needs no backoff to be correct.
    """
    redis = _StatefulBudgetRedis()
    sleep = AsyncMock()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    monkeypatch.setattr(litellm_service.asyncio, "sleep", sleep)
    key = litellm_service._budget_key("tenant-a")

    accepted, _current, amount = await litellm_service._reserve_budget_amount(
        key,
        cap=Decimal("100"),
        recorded_spend=Decimal(0),
        reservation_id="request-contention",
    )

    assert accepted is True
    assert amount == Decimal("1.0")
    assert len(redis.calls) == 1
    sleep.assert_not_awaited()

    reservation = _BudgetReservation(key=key, amount=amount, reservation_id="request-contention")

    assert await litellm_service._release_budget_reservation(reservation) is True
    assert redis.store[reservation.lease_key] == "released"
    assert key not in redis.store


async def test_concurrent_reservations_cannot_lose_an_increment(monkeypatch):
    """The property the atomic script buys: two reservations both land."""
    redis = _StatefulBudgetRedis()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    key = litellm_service._budget_key("tenant-a")

    first, second = await asyncio.gather(
        litellm_service._reserve_budget_amount(
            key, cap=Decimal("100"), recorded_spend=Decimal(0), reservation_id="request-a"
        ),
        litellm_service._reserve_budget_amount(
            key, cap=Decimal("100"), recorded_spend=Decimal(0), reservation_id="request-b"
        ),
    )

    assert first[0] is True and second[0] is True
    assert Decimal(redis.store[key]) == first[2] + second[2]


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


async def test_rate_limit_reservation_trace_retains_budget_on_admit_and_releases_on_block(monkeypatch):
    """``rate_limit_reservation`` is a contention probe: it reads 0ms whenever
    no limit is configured (``_check_llm_rate_limit_for_user`` returns without
    touching Redis), and it is the only per-request record of how long the
    shared RPM allocation took to acquire once a limit *is* configured. It
    therefore has to survive both outcomes — admitted and rejected — because a
    probe that disappears exactly when the limiter bites is worthless. A
    successful preflight retains its budget lease for durable accounting; only
    the rejected path releases it here.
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
    admitted_spans = admitted["_trace_diagnostics"]["prepare_model_stream"]["spans"]
    assert "release_budget_reservation" not in {span["name"] for span in admitted_spans}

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
