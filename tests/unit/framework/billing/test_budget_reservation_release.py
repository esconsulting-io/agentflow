from unittest.mock import AsyncMock, Mock

import pytest

from framework.billing import budget_reservation_release as release

pytestmark = pytest.mark.unit


def _payload() -> dict[str, object]:
    return {
        "usage_event_key": "usage-1",
        "provider": "openai",
        "model_name": "openai/gpt-5.4-mini",
        "reservations": [{"key": "budget-key", "reservation_id": "reservation-1"}],
    }


@pytest.mark.asyncio
async def test_release_uses_bounded_budget_redis_client(monkeypatch: pytest.MonkeyPatch) -> None:
    redis_client = Mock(eval=AsyncMock(return_value=1))
    create_client = Mock(return_value=redis_client)
    close_client = AsyncMock()
    monkeypatch.setattr(release, "REDIS_URL", "redis://budget.example/0")
    monkeypatch.setattr(release, "AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS", 275)
    monkeypatch.setattr(release, "AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS", 825)
    monkeypatch.setattr(release, "create_budget_redis_client", create_client)
    monkeypatch.setattr("framework.utils.redis_pool.close_redis_client", close_client)

    await release.release_budget_reservations(_payload())

    create_client.assert_called_once_with(
        "redis://budget.example/0",
        max_connections=1,
        pool_wait_seconds=0.275,
        socket_timeout_seconds=0.825,
    )
    close_client.assert_awaited_once_with(redis_client)


@pytest.mark.asyncio
async def test_release_timeout_remains_retryable_and_closes_client(monkeypatch: pytest.MonkeyPatch) -> None:
    redis_client = Mock(eval=AsyncMock(side_effect=TimeoutError("Redis read timed out")))
    close_client = AsyncMock()
    monkeypatch.setattr(release, "REDIS_URL", "redis://budget.example/0")
    monkeypatch.setattr(release, "create_budget_redis_client", Mock(return_value=redis_client))
    monkeypatch.setattr("framework.utils.redis_pool.close_redis_client", close_client)

    with pytest.raises(TimeoutError, match="Redis read timed out"):
        await release.release_budget_reservations(_payload())

    close_client.assert_awaited_once_with(redis_client)


@pytest.mark.asyncio
async def test_missing_lease_completes_instead_of_retrying_forever(monkeypatch: pytest.MonkeyPatch) -> None:
    """A vanished lease is a completed release: there is no held capacity left."""
    redis_client = Mock(eval=AsyncMock(return_value=0))
    close_client = AsyncMock()
    monkeypatch.setattr(release, "REDIS_URL", "redis://budget.example/0")
    monkeypatch.setattr(release, "create_budget_redis_client", Mock(return_value=redis_client))
    monkeypatch.setattr("framework.utils.redis_pool.close_redis_client", close_client)

    await release.release_budget_reservations(_payload())

    close_client.assert_awaited_once_with(redis_client)


@pytest.mark.asyncio
async def test_missing_lease_still_releases_every_other_reservation(monkeypatch: pytest.MonkeyPatch) -> None:
    """One absent lease must not strand the sibling lease that is still held."""
    redis_client = Mock(eval=AsyncMock(side_effect=[0, 1]))
    monkeypatch.setattr(release, "REDIS_URL", "redis://budget.example/0")
    monkeypatch.setattr(release, "create_budget_redis_client", Mock(return_value=redis_client))
    monkeypatch.setattr("framework.utils.redis_pool.close_redis_client", AsyncMock())
    payload = _payload()
    payload["reservations"] = [
        {"key": "tenant-budget-key", "reservation_id": "reservation-1"},
        {"key": "user-budget-key", "reservation_id": "reservation-1"},
    ]

    await release.release_budget_reservations(payload)

    assert redis_client.eval.await_count == 2
    assert [call.args[2] for call in redis_client.eval.await_args_list] == [
        "tenant-budget-key",
        "user-budget-key",
    ]
