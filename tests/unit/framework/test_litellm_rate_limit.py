import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.llm import litellm_service
from framework.llm.litellm_service import (
    LLMRateLimitExceeded,
    TenantBudgetExceeded,
    UserBudgetExceeded,
    check_and_reserve_tenant_capacity,
    check_llm_rate_limit,
    release_budget_reservation,
    settle_tenant_budget_reservation,
    settle_user_budget_reservation,
    suppress_budget_reservation_settlement,
)


@pytest.fixture(autouse=True)
def _isolate_rate_limit_state(monkeypatch):
    litellm_service._rate_limit_counts.clear()
    litellm_service._budget_locks.clear()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: None)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 0)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 0)
    yield
    litellm_service._rate_limit_counts.clear()
    litellm_service._budget_locks.clear()


class _FailingRedisAdjustmentClient:
    async def eval(self, *_args):
        raise TimeoutError("redis adjustment result unknown")


def _patch_recorded_spend(monkeypatch, spends: dict[tuple[str, str | None], float]) -> None:
    async def _fake_recorded_spend(tenant_id: str | None, user_id: str | None = None) -> float:
        if not tenant_id:
            return 0.0
        return spends.get((tenant_id, user_id), 0.0)

    async def _fake_recorded_spends(tenant_id: str | None, user_id: str | None) -> tuple[float, float]:
        if not tenant_id:
            return 0.0, 0.0
        tenant_spend = spends.get((tenant_id, None), 0.0)
        user_spend = spends.get((tenant_id, user_id), 0.0) if user_id is not None else 0.0
        return tenant_spend, user_spend

    monkeypatch.setattr(litellm_service, "_recorded_monthly_usage_spend", _fake_recorded_spend)
    monkeypatch.setattr(litellm_service, "_recorded_monthly_usage_spends", _fake_recorded_spends)


async def test_tenant_rate_limit_blocks_after_configured_limit(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 1)

    await check_llm_rate_limit("tenant-a")

    with pytest.raises(LLMRateLimitExceeded) as exc_info:
        await check_llm_rate_limit("tenant-a")

    assert exc_info.value.scope == "tenant"
    assert exc_info.value.limit == 1
    assert exc_info.value.retry_after_seconds > 0


async def test_user_rate_limit_is_scoped_under_tenant(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 1)

    await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))
    await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id="auth0|bob"))

    with pytest.raises(LLMRateLimitExceeded) as exc_info:
        await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))

    assert exc_info.value.scope == "user"
    assert exc_info.value.user_id == "auth0|alice"


async def test_user_rate_limit_rejections_do_not_consume_tenant_capacity(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 2)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 1)

    await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))

    with pytest.raises(LLMRateLimitExceeded) as exc_info:
        await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))

    assert exc_info.value.scope == "user"
    await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id="auth0|bob"))


async def test_tenant_rate_limit_rejections_roll_back_user_reservation(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 1)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 2)

    await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))

    with pytest.raises(LLMRateLimitExceeded) as exc_info:
        await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id="auth0|bob"))

    assert exc_info.value.scope == "tenant"
    bob_key = litellm_service._rate_limit_key(scope="user", tenant_id="tenant-a", user_id="auth0|bob")
    assert bob_key not in litellm_service._rate_limit_counts


async def test_tenant_budget_rejection_does_not_consume_rate_limit(monkeypatch):
    """Budget-exceeded preflight must not reserve RPM capacity.

    Otherwise a budget-exhausted user looping retries silently drains the
    tenant's shared rate-limit allocation away from in-budget peers.
    """
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 5)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 5)

    _patch_recorded_spend(monkeypatch, {("tenant-a", None): 50.0})

    async def _fake_cap(_tenant_id: str) -> float:
        return 10.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_cap)

    with pytest.raises(TenantBudgetExceeded):
        await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))

    tenant_key = litellm_service._rate_limit_key(scope="tenant", tenant_id="tenant-a")
    user_key = litellm_service._rate_limit_key(scope="user", tenant_id="tenant-a", user_id="auth0|alice")
    assert tenant_key not in litellm_service._rate_limit_counts
    assert user_key not in litellm_service._rate_limit_counts


async def test_user_budget_rejection_does_not_consume_rate_limit(monkeypatch):
    """Per-user budget rejection must also leave shared RPM untouched."""
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 5)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 5)

    reservations: dict[str, float] = {}
    _patch_recorded_spend(monkeypatch, {("tenant-a", "auth0|alice"): 50.0})
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", reservations)

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return 1.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)
    with pytest.raises(UserBudgetExceeded):
        await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))

    assert reservations.get(litellm_service._budget_key("tenant-a"), 0.0) == pytest.approx(0.0)
    tenant_key = litellm_service._rate_limit_key(scope="tenant", tenant_id="tenant-a")
    user_key = litellm_service._rate_limit_key(scope="user", tenant_id="tenant-a", user_id="auth0|alice")
    assert tenant_key not in litellm_service._rate_limit_counts
    assert user_key not in litellm_service._rate_limit_counts


async def test_governance_preflight_releases_budget_when_credentials_fail(monkeypatch):
    budget = AsyncMock(return_value=None)
    credentials_error = RuntimeError("credential lookup failed")
    credentials = AsyncMock(side_effect=credentials_error)
    release = AsyncMock(return_value=None)
    monkeypatch.setattr(litellm_service, "check_and_reserve_tenant_capacity", budget)
    monkeypatch.setattr(litellm_service, "resolve_tenant_litellm_credentials", credentials)
    monkeypatch.setattr(litellm_service, "release_budget_reservation", release)

    context = SimpleNamespace(user_id="auth0|alice")
    with pytest.raises(RuntimeError, match="credential lookup failed"):
        await litellm_service._resolve_litellm_credentials_with_governance(
            "tenant-a",
            context=context,
            target_model="openai/gpt-5.4",
        )

    budget.assert_awaited_once_with("tenant-a", context=context, response_metadata=None)
    credentials.assert_awaited_once_with("tenant-a", "openai/gpt-5.4")
    release.assert_awaited_once_with("tenant-a", "auth0|alice")


async def test_governance_preflight_preserves_budget_failure_precedence(monkeypatch):
    budget_error = TenantBudgetExceeded(tenant_id="tenant-a", current_spend=5.0, limit=1.0)
    budget = AsyncMock(side_effect=budget_error)
    credentials = AsyncMock(side_effect=RuntimeError("credential lookup failed"))
    release = AsyncMock(return_value=None)
    monkeypatch.setattr(litellm_service, "check_and_reserve_tenant_capacity", budget)
    monkeypatch.setattr(litellm_service, "resolve_tenant_litellm_credentials", credentials)
    monkeypatch.setattr(litellm_service, "release_budget_reservation", release)

    with pytest.raises(TenantBudgetExceeded):
        await litellm_service._resolve_litellm_credentials_with_governance(
            "tenant-a",
            context=SimpleNamespace(user_id="auth0|alice"),
            target_model="openai/gpt-5.4",
        )

    release.assert_not_awaited()


async def test_governance_preflight_records_split_diagnostics(monkeypatch):
    budget = AsyncMock(return_value=None)
    rate_limit = AsyncMock(return_value=None)
    credentials = AsyncMock(return_value=SimpleNamespace(params={"api_key": "secret"}))
    monkeypatch.setattr(litellm_service, "_reserve_tenant_and_user_budget", budget)
    monkeypatch.setattr(litellm_service, "_check_llm_rate_limit_for_user", rate_limit)
    monkeypatch.setattr(litellm_service, "resolve_tenant_litellm_credentials", credentials)

    context = SimpleNamespace(user_id="auth0|alice")
    response_metadata: dict[str, object] = {}
    await litellm_service._resolve_litellm_credentials_with_governance(
        "tenant-a",
        context=context,
        target_model="openai/gpt-5.4",
        response_metadata=response_metadata,
    )

    rate_limit.assert_awaited_once_with("tenant-a", "auth0|alice")
    spans = response_metadata["_trace_diagnostics"]["open_model_stream"]["spans"]  # type: ignore[index]
    span_names = {span["name"] for span in spans}
    assert {"credential_lookup", "budget_reservation", "rate_limit_reservation"} <= span_names


async def test_budget_reservation_records_policy_and_counter_diagnostics(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)
    _patch_recorded_spend(monkeypatch, {})

    async def _tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _user_cap(_tenant_id: str, _user_id: str) -> float:
        return 10.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _user_cap)

    response_metadata: dict[str, object] = {}
    await check_and_reserve_tenant_capacity(
        "tenant-a",
        context=SimpleNamespace(user_id="auth0|alice"),
        response_metadata=response_metadata,
    )
    await release_budget_reservation("tenant-a", "auth0|alice")

    spans = response_metadata["_trace_diagnostics"]["open_model_stream"]["spans"]  # type: ignore[index]
    spans_by_name = {span["name"]: span for span in spans}
    assert {"budget_reservation", "budget_policy_read", "budget_counter_reservation"} <= set(spans_by_name)
    assert spans_by_name["budget_policy_read"]["result"] == {
        "has_user_id": True,
        "tenant_cap_configured": True,
        "user_cap_configured": True,
        "user_cap_read_failed": False,
    }
    assert spans_by_name["budget_counter_reservation"]["result"] == {
        "tenant_cap_configured": True,
        "user_cap_configured": True,
        "counter_path": "individual",
        "reserved": True,
    }


async def test_governance_preflight_keeps_budget_reservation_in_caller_context(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)
    _patch_recorded_spend(monkeypatch, {})

    async def _fake_cap(_tenant_id: str) -> float:
        return 100.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_cap)
    monkeypatch.setattr(
        litellm_service,
        "resolve_tenant_litellm_credentials",
        AsyncMock(return_value=SimpleNamespace(params={})),
    )

    await litellm_service._resolve_litellm_credentials_with_governance(
        "tenant-a",
        context=None,
        target_model="openai/gpt-5.4",
    )
    await settle_tenant_budget_reservation("tenant-a")

    assert spend[litellm_service._budget_key("tenant-a")] == pytest.approx(0.0)


async def test_suppressed_reservations_do_not_double_settle_child_tasks(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)
    _patch_recorded_spend(monkeypatch, {})

    async def _fake_cap(_tenant_id: str) -> float:
        return 100.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_cap)

    tenant_id = "tenant-a"
    key = litellm_service._budget_key(tenant_id)
    await check_and_reserve_tenant_capacity(tenant_id)
    assert spend[key] == pytest.approx(1.0)

    async def child_record() -> None:
        await settle_tenant_budget_reservation(tenant_id)

    with suppress_budget_reservation_settlement():
        await asyncio.gather(child_record(), child_record())

    assert spend[key] == pytest.approx(1.0)
    await release_budget_reservation(tenant_id)
    assert spend[key] == pytest.approx(0.0)


async def test_budget_reservation_settles_original_month_key(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)

    old_key = "budget_reservation:tenant-a:2099-01"
    spend[old_key] = 1.0
    token = litellm_service._tenant_budget_reservations.set(
        (litellm_service._BudgetReservation(key=old_key, amount=1.0),)
    )
    try:
        await settle_tenant_budget_reservation("tenant-a")
    finally:
        litellm_service._tenant_budget_reservations.reset(token)

    assert spend[old_key] == pytest.approx(0.0)


async def test_redis_budget_mutation_failures_do_not_fall_back_to_memory(monkeypatch):
    class _FailingRedis:
        async def eval(self, *_args):
            raise TimeoutError("redis mutation result unknown")

    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: _FailingRedis())
    _patch_recorded_spend(monkeypatch, {})

    async def _fake_cap(_tenant_id: str) -> float:
        return 100.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_cap)

    with pytest.raises(RuntimeError, match="Redis budget reservation failed"):
        await check_and_reserve_tenant_capacity("tenant-a")

    assert spend == {}


async def test_redis_combined_budget_reservation_uses_one_eval_for_tenant_and_user(monkeypatch):
    class _Redis:
        def __init__(self) -> None:
            self.calls: list[tuple[int, tuple[object, ...]]] = []

        async def eval(self, _script, numkeys, *args):
            self.calls.append((numkeys, args))
            assert numkeys == 2
            return [1, "1.0", "1.0", 1, "1.0", "1.0"]

    redis = _Redis()
    tenant_token = litellm_service._tenant_budget_reservations.set(())
    user_token = litellm_service._user_budget_reservations.set(())
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return 25.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)
    _patch_recorded_spend(monkeypatch, {})
    try:
        await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))

        assert len(redis.calls) == 1
        numkeys, args = redis.calls[0]
        assert numkeys == 2
        assert args[:2] == (
            litellm_service._budget_key("tenant-a"),
            litellm_service._user_budget_key("tenant-a", "auth0|alice"),
        )
        assert litellm_service._tenant_budget_reservations.get() == (
            litellm_service._BudgetReservation(key=litellm_service._budget_key("tenant-a"), amount=1.0),
        )
        assert litellm_service._user_budget_reservations.get() == (
            litellm_service._BudgetReservation(
                key=litellm_service._user_budget_key("tenant-a", "auth0|alice"),
                amount=1.0,
            ),
        )
    finally:
        litellm_service._user_budget_reservations.reset(user_token)
        litellm_service._tenant_budget_reservations.reset(tenant_token)


async def test_redis_combined_budget_reservation_user_rejection_does_not_reserve_tenant(monkeypatch):
    class _Redis:
        async def eval(self, _script, numkeys, *_args):
            assert numkeys == 2
            return [1, "7.5", "0", 0, "25.0", "0"]

    tenant_token = litellm_service._tenant_budget_reservations.set(())
    user_token = litellm_service._user_budget_reservations.set(())
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: _Redis())

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return 25.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)
    _patch_recorded_spend(monkeypatch, {})
    try:
        with pytest.raises(UserBudgetExceeded):
            await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))

        assert litellm_service._tenant_budget_reservations.get() == ()
        assert litellm_service._user_budget_reservations.get() == ()
    finally:
        litellm_service._user_budget_reservations.reset(user_token)
        litellm_service._tenant_budget_reservations.reset(tenant_token)


async def test_redis_tenant_reservation_release_failure_does_not_fall_back_to_memory(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: _FailingRedisAdjustmentClient())
    token = litellm_service._tenant_budget_reservations.set(
        (litellm_service._BudgetReservation(key=litellm_service._budget_key("tenant-a"), amount=1.0),)
    )

    try:
        with pytest.raises(RuntimeError, match="Redis budget adjustment failed"):
            await settle_tenant_budget_reservation("tenant-a")
    finally:
        litellm_service._tenant_budget_reservations.reset(token)

    assert spend == {}


async def test_redis_user_reservation_release_failure_does_not_fall_back_to_memory(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: _FailingRedisAdjustmentClient())
    token = litellm_service._user_budget_reservations.set(
        (
            litellm_service._BudgetReservation(
                key=litellm_service._user_budget_key("tenant-a", "auth0|alice"),
                amount=1.0,
            ),
        )
    )

    try:
        with pytest.raises(RuntimeError, match="Redis budget adjustment failed"):
            await settle_user_budget_reservation("tenant-a", "auth0|alice")
    finally:
        litellm_service._user_budget_reservations.reset(token)

    assert spend == {}


async def test_redis_ttl_failure_does_not_double_count_in_memory(monkeypatch):
    """Bugbot regression: a Redis `incr` that succeeds followed by an
    `expire`/`ttl` failure must NOT fall through to the in-memory counter.
    Falling through would commit two increments for one request and
    `_decrement_rate_limit_counter` only rolls back Redis, leaving the
    in-memory counter inflated until the window expired."""

    class _PartialRedis:
        def __init__(self) -> None:
            self.counts: dict[str, int] = {}

        async def incr(self, key: str) -> int:
            self.counts[key] = self.counts.get(key, 0) + 1
            return self.counts[key]

        async def expire(self, _key: str, _ttl: int) -> None:
            raise RuntimeError("redis blip")

        async def ttl(self, _key: str) -> int:
            raise RuntimeError("redis blip")

        async def decr(self, key: str) -> int:
            self.counts[key] = self.counts.get(key, 0) - 1
            return self.counts[key]

        async def delete(self, key: str) -> None:
            self.counts.pop(key, None)

    redis = _PartialRedis()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 10)

    await check_llm_rate_limit("tenant-a")

    tenant_key = litellm_service._rate_limit_key(scope="tenant", tenant_id="tenant-a")
    assert redis.counts[tenant_key] == 1
    # Crucial: the in-memory counter must NOT have been incremented.
    assert tenant_key not in litellm_service._rate_limit_counts


def test_budget_lock_prunes_unlocked_prior_month_keys():
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    old_key = "budget_reservation:tenant-a:2000-01"
    current_key = f"budget_reservation:tenant-a:{current_month}"
    litellm_service._budget_locks[old_key] = asyncio.Lock()

    current_lock = litellm_service._budget_lock(current_key)

    assert old_key not in litellm_service._budget_locks
    assert litellm_service._budget_locks[current_key] is current_lock


async def test_budget_lock_prune_keeps_locked_prior_month_keys():
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    old_key = "budget_reservation:tenant-a:2000-01"
    current_key = f"budget_reservation:tenant-a:{current_month}"
    old_lock = asyncio.Lock()
    await old_lock.acquire()
    litellm_service._budget_locks[old_key] = old_lock
    try:
        litellm_service._budget_lock(current_key)
    finally:
        old_lock.release()

    assert litellm_service._budget_locks[old_key] is old_lock


def test_budget_lock_map_is_bounded_by_lru(monkeypatch):
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    monkeypatch.setattr(litellm_service, "_BUDGET_LOCK_MAX_KEYS", 2)

    for index in range(3):
        litellm_service._budget_lock(f"budget_reservation:tenant-{index}:{current_month}")

    assert len(litellm_service._budget_locks) == 2
    assert f"budget_reservation:tenant-0:{current_month}" not in litellm_service._budget_locks
