import pytest

from framework.llm import litellm_service


class _TruncatedRedis:
    async def mget(self, keys: list[str]) -> list[object]:
        return [1.25]


class _CanonicalReservationRedis:
    def __init__(self) -> None:
        self.month = litellm_service.datetime.now(litellm_service.timezone.utc).strftime("%Y-%m")
        self.scan_pattern: str | None = None
        self.mget_keys: list[str] = []

    async def scan_iter(self, *, match: str, count: int):
        assert count == 1000
        self.scan_pattern = match
        yield f"budget_reservation:user:tenant-a:afp:v1:alice:{self.month}"
        yield f"budget_reservation:user:tenant-a: afp:v1:legacy :{self.month}"
        yield f"budget_reservation:user:tenant-a:afp:v1:alice:{self.month}:lease:lease-1"

    async def mget(self, keys: list[str]) -> list[object]:
        self.mget_keys = keys
        return [1.5, 0.5]


@pytest.mark.asyncio
async def test_live_budget_reservation_balances_rejects_truncated_redis_mget(monkeypatch):
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: _TruncatedRedis())

    with pytest.raises(RuntimeError, match="response shape"):
        await litellm_service.get_live_budget_reservation_balances("tenant-a", ["user-a"])


@pytest.mark.asyncio
async def test_live_budget_reservation_balances_discovers_user_aggregate_without_lease_keys(monkeypatch):
    redis = _CanonicalReservationRedis()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    monkeypatch.setattr(
        litellm_service,
        "_budget_key",
        lambda _tenant: f"budget_reservation:tenant-a:{redis.month}",
    )

    tenant_reserved, user_reserved = await litellm_service.get_live_budget_reservation_balances("tenant-a")

    assert redis.scan_pattern == f"budget_reservation:user:tenant-a:*:{redis.month}"
    assert redis.mget_keys == [
        f"budget_reservation:tenant-a:{redis.month}",
        f"budget_reservation:user:tenant-a:afp:v1:alice:{redis.month}",
    ]
    assert tenant_reserved == 1.5
    assert user_reserved == {"afp:v1:alice": 0.5}


@pytest.mark.asyncio
async def test_reservation_balances_batch_large_principal_roster(monkeypatch):
    class BatchedRedis:
        calls: list[int] = []

        async def mget(self, keys):
            self.calls.append(len(keys))
            return ["0.000000001"] * len(keys)

    redis = BatchedRedis()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    tenant, users = await litellm_service.get_live_budget_reservation_balances(
        "tenant-a", [f"user-{index}" for index in range(2500)]
    )
    assert redis.calls == [1000, 1000, 501]
    assert len(users) == 2500
    assert str(tenant) == "1E-9"
    assert all(value == tenant for value in users.values())
