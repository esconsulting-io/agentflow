import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from framework.llm import litellm_service
from framework.llm.litellm_service import (
    LLMRateLimitExceeded,
    TenantBudgetExceeded,
    UserBudgetExceeded,
    check_and_reserve_tenant_capacity,
    check_llm_rate_limit,
    record_tenant_spend,
    record_user_spend,
    release_budget_reservation,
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


class _FailingRedisPipeline:
    def incrbyfloat(self, *_args):
        return None

    def expire(self, *_args):
        return None

    async def execute(self):
        raise TimeoutError("redis write result unknown")


class _FailingRedisPipelineClient:
    def pipeline(self):
        return _FailingRedisPipeline()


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

    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_tenant_spend", spend)

    async def _fake_cap(_tenant_id: str) -> float:
        return 10.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_cap)
    spend[litellm_service._budget_key("tenant-a")] = 50.0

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

    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_tenant_spend", spend)

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return 1.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)
    spend[litellm_service._budget_key("tenant-a")] = 0.0
    spend[litellm_service._user_budget_key("tenant-a", "auth0|alice")] = 50.0

    with pytest.raises(UserBudgetExceeded):
        await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id="auth0|alice"))

    tenant_key = litellm_service._rate_limit_key(scope="tenant", tenant_id="tenant-a")
    user_key = litellm_service._rate_limit_key(scope="user", tenant_id="tenant-a", user_id="auth0|alice")
    assert tenant_key not in litellm_service._rate_limit_counts
    assert user_key not in litellm_service._rate_limit_counts


async def test_suppressed_reservations_do_not_double_settle_child_tasks(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_tenant_spend", spend)
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)

    async def _fake_cap(_tenant_id: str) -> float:
        return 100.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_cap)

    tenant_id = "tenant-a"
    key = litellm_service._budget_key(tenant_id)
    await check_and_reserve_tenant_capacity(tenant_id)
    assert spend[key] == pytest.approx(1.0)

    async def child_record() -> None:
        await record_tenant_spend(tenant_id, 0.25)

    with suppress_budget_reservation_settlement():
        await asyncio.gather(child_record(), child_record())

    assert spend[key] == pytest.approx(1.5)
    await release_budget_reservation(tenant_id)
    assert spend[key] == pytest.approx(0.5)


async def test_budget_reservation_settles_original_month_key(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_tenant_spend", spend)

    old_key = "budget:tenant-a:2099-01"
    spend[old_key] = 1.0
    token = litellm_service._tenant_budget_reservations.set(
        (litellm_service._BudgetReservation(key=old_key, amount=1.0),)
    )
    try:
        await record_tenant_spend("tenant-a", 0.25)
    finally:
        litellm_service._tenant_budget_reservations.reset(token)

    assert spend[old_key] == pytest.approx(0.25)


async def test_redis_budget_mutation_failures_do_not_fall_back_to_memory(monkeypatch):
    class _FailingRedis:
        async def eval(self, *_args):
            raise TimeoutError("redis mutation result unknown")

    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_tenant_spend", spend)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: _FailingRedis())

    async def _fake_cap(_tenant_id: str) -> float:
        return 100.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_cap)

    with pytest.raises(RuntimeError, match="Redis budget reservation failed"):
        await check_and_reserve_tenant_capacity("tenant-a")

    assert spend == {}


async def test_redis_tenant_spend_write_failure_does_not_fall_back_to_memory(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_tenant_spend", spend)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: _FailingRedisPipelineClient())

    with pytest.raises(RuntimeError, match="Redis budget write failed"):
        await record_tenant_spend("tenant-a", 0.25)

    assert spend == {}


async def test_redis_user_spend_write_failure_does_not_fall_back_to_memory(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_tenant_spend", spend)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: _FailingRedisPipelineClient())

    with pytest.raises(RuntimeError, match="Redis user budget write failed"):
        await record_user_spend("tenant-a", "auth0|alice", 0.25)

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
    old_key = "budget:tenant-a:2000-01"
    current_key = f"budget:tenant-a:{current_month}"
    litellm_service._budget_locks[old_key] = asyncio.Lock()

    current_lock = litellm_service._budget_lock(current_key)

    assert old_key not in litellm_service._budget_locks
    assert litellm_service._budget_locks[current_key] is current_lock


async def test_budget_lock_prune_keeps_locked_prior_month_keys():
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    old_key = "budget:tenant-a:2000-01"
    current_key = f"budget:tenant-a:{current_month}"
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
        litellm_service._budget_lock(f"budget:tenant-{index}:{current_month}")

    assert len(litellm_service._budget_locks) == 2
    assert f"budget:tenant-0:{current_month}" not in litellm_service._budget_locks
