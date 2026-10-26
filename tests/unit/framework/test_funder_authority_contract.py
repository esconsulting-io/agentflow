"""Reject inexact monetary inputs before any authority I/O."""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from redis.exceptions import NoPermissionError

from framework.budget.funder_authority import MAX_UNITS, AuthorityUnavailable, FunderRedisAuthority, usd_units


@pytest.mark.parametrize(
    "value",
    [
        0.1,
        "1",
        1,
        True,
        None,
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-1"),
        Decimal("0.000000001"),
        Decimal("90071992.54740992"),
    ],
)
def test_money_rejects_lossy_or_out_of_range_values(value):
    with pytest.raises(ValueError):
        usd_units(value)


def test_money_retains_all_eight_places():
    assert usd_units(Decimal("0.2174073")) == 21740730
    assert usd_units(Decimal("90071992.54740991")) == MAX_UNITS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "memory_info",
    [
        {},
        {"maxmemory_policy": "allkeys-lru"},
        {"maxmemory_policy": "allkeys-lfu"},
        {"maxmemory_policy": "allkeys-random"},
        {"maxmemory_policy": "volatile-lfu"},
        {"maxmemory_policy": "volatile-random"},
        {"maxmemory_policy": "volatile-ttl"},
        {"maxmemory_policy": None},
        {"maxmemory_policy": "NOEVICTION"},
        None,
        [],
    ],
)
async def test_startup_rejects_unsupported_policy_before_loading_scripts(monkeypatch, memory_info):
    pool = MagicMock(aclose=AsyncMock())
    client = MagicMock(
        execute_command=AsyncMock(return_value=True),
        info=AsyncMock(return_value=memory_info),
        script_load=AsyncMock(),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr("redis.asyncio.BlockingConnectionPool.from_url", lambda *_args, **_kwargs: pool)
    monkeypatch.setattr("redis.asyncio.Redis", lambda **_kwargs: client)

    with pytest.raises(AuthorityUnavailable, match="Budget Redis startup failed") as error:
        async with FunderRedisAuthority.connect("redis://unused:6379"):
            pytest.fail("Unproven eviction policy must never yield an authority")
    assert str(error.value.__cause__) == "Budget authority requires noeviction or volatile-lru Redis"
    client.script_load.assert_not_awaited()
    client.aclose.assert_awaited_once()
    pool.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_startup_info_permission_failure_is_not_a_policy_bypass(monkeypatch):
    denied = NoPermissionError("INFO denied")
    pool = MagicMock(aclose=AsyncMock())
    client = MagicMock(
        execute_command=AsyncMock(return_value=True),
        info=AsyncMock(side_effect=denied),
        script_load=AsyncMock(),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr("redis.asyncio.BlockingConnectionPool.from_url", lambda *_args, **_kwargs: pool)
    monkeypatch.setattr("redis.asyncio.Redis", lambda **_kwargs: client)

    with pytest.raises(AuthorityUnavailable, match="Budget Redis startup failed") as error:
        async with FunderRedisAuthority.connect("redis://unused:6379"):
            pytest.fail("Denied INFO must never yield an authority")
    assert error.value.__cause__ is denied
    client.script_load.assert_not_awaited()
    client.aclose.assert_awaited_once()
    pool.aclose.assert_awaited_once()
