"""Unit tests for ``framework.utils.shared_cache.SharedCache``.

Covers:
- In-process fallback when Redis is unavailable (``REDIS_URL`` unset or
  the client library raises on import)
- Redis hit path with a mocked async client
- Redis miss + local hit (fallback protection during transient outages)
- Redis error tolerance on both reads and writes
- TTL expiry on both backends
- LRU eviction on the local fallback
- JSON serialization failures fall through to local-only without
  crashing the caller
- Metric emission for every hit/miss + backend combination
- Namespacing + cache-name validation
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.utils import shared_cache as shared_cache_module
from framework.utils.shared_cache import (
    SharedCache,
    _emit_metric,
    _InProcessTTLLRU,
    close_shared_cache_clients,
)

pytestmark = pytest.mark.unit


@pytest.fixture()
def _mock_metrics_client():
    client = MagicMock()
    with patch("framework.observability.metrics.MetricsClient.get", return_value=client):
        yield client


@pytest.fixture()
def _no_redis(monkeypatch):
    """Force ``REDIS_URL`` to be None so SharedCache takes the local path."""
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", None, raising=False)
    yield


@pytest.fixture()
def _monotonic_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    now = 0.0

    def monotonic() -> float:
        return now

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(shared_cache_module, "time", SimpleNamespace(monotonic=monotonic))
    return advance


# ---------------------------------------------------------------------------
# _InProcessTTLLRU
# ---------------------------------------------------------------------------


def test_in_process_cache_ttl_expiry(_monotonic_clock: Callable[[float], None]):
    cache = _InProcessTTLLRU(max_size=3, ttl_sec=0.05)
    cache.set("a", 1)
    assert cache.get("a") == 1
    _monotonic_clock(0.08)
    assert cache.get("a") is None


def test_in_process_cache_lru_eviction():
    cache = _InProcessTTLLRU(max_size=3, ttl_sec=60)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    cache.get("a")  # bump 'a' to most-recent
    cache.set("d", 4)  # evicts oldest → 'b'
    assert cache.get("a") == 1
    assert cache.get("b") is None
    assert cache.get("c") == 3
    assert cache.get("d") == 4


def test_in_process_cache_overwrite_updates_value_and_position():
    cache = _InProcessTTLLRU(max_size=3, ttl_sec=60)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    cache.set("a", 99)
    cache.set("d", 4)
    assert cache.get("a") == 99
    assert cache.get("b") is None


# ---------------------------------------------------------------------------
# SharedCache: local-only path (no Redis)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_cache_local_fallback_hit(_no_redis, _mock_metrics_client):
    cache = SharedCache(cache_name="test_local", ttl_sec=60)
    await cache.set("k1", {"value": 42})
    result = await cache.get("k1")
    assert result == {"value": 42}

    # Metric tagged backend:local (Redis unavailable so set didn't push there;
    # get falls through to the local store).
    last_call = _mock_metrics_client.increment.call_args
    assert last_call.args[0] == "shared_cache"
    tags = last_call.kwargs["tags"]
    assert "cache:test_local" in tags
    assert "outcome:hit" in tags
    assert "backend:local" in tags


@pytest.mark.asyncio
async def test_shared_cache_miss_emits_none_backend(_no_redis, _mock_metrics_client):
    cache = SharedCache(cache_name="test_miss", ttl_sec=60)
    result = await cache.get("nothing")
    assert result is None

    last_call = _mock_metrics_client.increment.call_args
    tags = last_call.kwargs["tags"]
    assert "outcome:miss" in tags
    assert "backend:none" in tags


@pytest.mark.asyncio
async def test_shared_cache_namespace_affects_redis_key(_no_redis):
    cache_a = SharedCache(cache_name="profile", ttl_sec=60, namespace="dev")
    cache_b = SharedCache(cache_name="profile", ttl_sec=60, namespace="prod")
    assert cache_a._redis_key("user1") == "agentflow_cache:dev:profile:user1"
    assert cache_b._redis_key("user1") == "agentflow_cache:prod:profile:user1"


def test_shared_cache_rejects_empty_cache_name():
    with pytest.raises(ValueError, match="non-empty"):
        SharedCache(cache_name="", ttl_sec=60)
    with pytest.raises(ValueError, match="non-empty"):
        SharedCache(cache_name="   ", ttl_sec=60)


# ---------------------------------------------------------------------------
# SharedCache: Redis path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_cache_redis_hit_returns_deserialized_value(_mock_metrics_client, monkeypatch):
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = '{"title": "Engineer", "is_manager": true}'

    cache = SharedCache(cache_name="profile", ttl_sec=60)

    # Inject the mock after construction to bypass the real redis.from_url.
    cache._redis = mock_redis
    cache._redis_checked = True

    result = await cache.get("tenant-a:user-1")
    assert result == {"title": "Engineer", "is_manager": True}
    mock_redis.get.assert_awaited_once_with("agentflow_cache:profile:tenant-a:user-1")

    # Metric tagged backend:redis
    tags = _mock_metrics_client.increment.call_args.kwargs["tags"]
    assert "backend:redis" in tags
    assert "outcome:hit" in tags


@pytest.mark.asyncio
async def test_redis_hit_populates_local_fallback_for_outage_protection(monkeypatch):
    """A worker that only reads from Redis must still build up its local
    cache so transient Redis outages don't force cold-fetch fallthroughs.
    """
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = '{"value": "from-redis"}'

    cache = SharedCache(cache_name="profile", ttl_sec=60)
    cache._redis = mock_redis
    cache._redis_checked = True

    # First read: Redis hit. Local fallback should now be populated.
    result_1 = await cache.get("k1")
    assert result_1 == {"value": "from-redis"}

    # Simulate a Redis outage for the second read.
    mock_redis.get.side_effect = ConnectionError("redis down")
    result_2 = await cache.get("k1")

    # Must still return the value — served from the local fallback that
    # got populated on the first Redis hit.
    assert result_2 == {"value": "from-redis"}


@pytest.mark.asyncio
async def test_local_first_read_short_circuits_redis_for_warm_key(_mock_metrics_client, monkeypatch):
    """After a warm key is loaded into local via a Redis hit, subsequent
    reads of the same key on the same worker must NOT pay a Redis
    round-trip. This is the whole point of the local-first read order
    — same-worker hot paths (tool-call loops, consecutive
    settings/history reads) stay O(1).
    """
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = '{"value": "warm"}'

    cache = SharedCache(cache_name="profile", ttl_sec=60)
    cache._redis = mock_redis
    cache._redis_checked = True

    # First read: local miss → Redis hit → populate local.
    result_1 = await cache.get("k1")
    assert result_1 == {"value": "warm"}
    assert mock_redis.get.await_count == 1

    # Second, third, fourth reads: all must short-circuit to local.
    for _ in range(3):
        result_n = await cache.get("k1")
        assert result_n == {"value": "warm"}

    # Redis was called exactly ONCE across all four reads.
    assert mock_redis.get.await_count == 1

    # All three post-warmup metrics should be tagged backend:local.
    local_hit_calls = [
        call for call in _mock_metrics_client.increment.call_args_list if "backend:local" in call.kwargs.get("tags", [])
    ]
    assert len(local_hit_calls) >= 3


@pytest.mark.asyncio
async def test_shared_cache_redis_write_serializes_and_sets_ttl(monkeypatch):
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)

    mock_redis = AsyncMock()
    cache = SharedCache(cache_name="profile", ttl_sec=300)
    cache._redis = mock_redis
    cache._redis_checked = True

    await cache.set("k1", {"title": "Manager"})

    mock_redis.set.assert_awaited_once()
    call_args = mock_redis.set.call_args
    assert call_args.args[0] == "agentflow_cache:profile:k1"
    assert call_args.args[1] == '{"title": "Manager"}'
    assert call_args.kwargs["ex"] == 300


@pytest.mark.asyncio
async def test_shared_cache_redis_read_error_is_a_cache_miss(_mock_metrics_client, monkeypatch):
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)

    mock_redis = AsyncMock()
    mock_redis.get.side_effect = ConnectionError("redis down")

    cache = SharedCache(cache_name="profile", ttl_sec=60)
    cache._redis = mock_redis
    cache._redis_checked = True

    result = await cache.get("k1")
    assert result is None
    mock_redis.get.assert_awaited_once()

    tags = _mock_metrics_client.increment.call_args.kwargs["tags"]
    assert "backend:none" in tags
    assert "outcome:miss" in tags


@pytest.mark.asyncio
async def test_shared_cache_redis_write_error_keeps_local_fallback(monkeypatch):
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)

    mock_redis = AsyncMock()
    mock_redis.set.side_effect = ConnectionError("redis down")

    cache = SharedCache(cache_name="profile", ttl_sec=60)
    cache._redis = mock_redis
    cache._redis_checked = True

    # Must not raise despite Redis write failure.
    await cache.set("k1", {"value": 1})

    # Local fallback still has the value.
    assert cache._local.get("k1") == {"value": 1}


@pytest.mark.asyncio
async def test_shared_cache_stalled_redis_operations_preserve_local_contract(monkeypatch):
    from config import settings as config_settings
    from framework.utils import shared_cache as shared_cache_module

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)
    monkeypatch.setattr(shared_cache_module, "_REDIS_OPERATION_TIMEOUT_SECONDS", 0.001)

    class _StalledRedis:
        async def get(self, _key: str) -> None:
            await asyncio.Event().wait()

        async def set(self, *_args, **_kwargs) -> None:
            await asyncio.Event().wait()

        async def delete(self, _key: str) -> None:
            await asyncio.Event().wait()

        async def scan(self, **_kwargs):
            await asyncio.Event().wait()

    cache = SharedCache(cache_name="profile", ttl_sec=60)
    cache._redis = _StalledRedis()
    cache._redis_checked = True

    assert await cache.get("missing") is None
    await cache.set("written", {"value": 1})
    assert cache._local.get("written") == {"value": 1}

    cache._local.set("tenant-a", {"value": 1})
    cache._local.set("tenant-a:user-1", {"value": 2})
    await cache.delete("tenant-a")
    await cache.delete_prefix("tenant-a:")

    assert cache._local.get("tenant-a") is None
    assert cache._local.get("tenant-a:user-1") is None


@pytest.mark.asyncio
async def test_shared_cache_prefix_invalidation_batches_redis_deletes(monkeypatch):
    from config import settings as config_settings
    from framework.utils import shared_cache as shared_cache_module

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)
    first_page = [
        f"agentflow_cache:profile:tenant-a:user-{index}"
        for index in range(shared_cache_module._REDIS_DELETE_BATCH_SIZE)
    ]
    second_page = ["agentflow_cache:profile:tenant-a:user-last"]

    class _RedisWithManyKeys:
        def __init__(self) -> None:
            self.delete = AsyncMock()
            self.scan_calls: list[int] = []

        async def scan(self, *, cursor: int, match: str, count: int):
            assert match == "agentflow_cache:profile:tenant-a:*"
            assert count == shared_cache_module._REDIS_DELETE_BATCH_SIZE
            self.scan_calls.append(cursor)
            return (17, first_page) if cursor == 0 else (0, second_page)

    redis = _RedisWithManyKeys()
    cache = SharedCache(cache_name="profile", ttl_sec=60)
    cache._redis = redis
    cache._redis_checked = True

    await cache.delete_prefix("tenant-a:")

    assert redis.scan_calls == [0, 17]
    assert [delete_call.args for delete_call in redis.delete.await_args_list] == [
        tuple(first_page),
        tuple(second_page),
    ]


@pytest.mark.asyncio
async def test_shared_cache_unserializable_value_skips_redis_keeps_local(monkeypatch):
    """Values that cannot be serialized skip Redis but still populate local.

    A self-referential dict triggers ``ValueError: Circular reference
    detected`` from json.dumps.
    """
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)

    mock_redis = AsyncMock()
    cache = SharedCache(cache_name="profile", ttl_sec=60)
    cache._redis = mock_redis
    cache._redis_checked = True

    # Self-referential dict — json.dumps raises ValueError regardless of
    # the ``default`` callback, since the recursion happens inside native
    # dict traversal before the fallback gets a chance.
    cyclic: dict = {"self": None}
    cyclic["self"] = cyclic
    await cache.set("k1", cyclic)

    # Redis write skipped because json.dumps raised ValueError.
    mock_redis.set.assert_not_called()
    # Local fallback still has the value.
    assert cache._local.get("k1") is cyclic


@pytest.mark.asyncio
async def test_shared_cache_non_json_value_skips_redis_without_stringifying(monkeypatch):
    """Redis entries must not change type just because ``str(value)`` works."""
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)

    mock_redis = AsyncMock()
    cache = SharedCache(cache_name="profile", ttl_sec=60)
    cache._redis = mock_redis
    cache._redis_checked = True

    lock = asyncio.Lock()
    await cache.set("k1", lock)

    mock_redis.set.assert_not_called()
    assert cache._local.get("k1") is lock


@pytest.mark.asyncio
async def test_shared_cache_malformed_redis_json_is_a_cache_miss(_mock_metrics_client, monkeypatch):
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379", raising=False)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = "not-json{"

    cache = SharedCache(cache_name="profile", ttl_sec=60)
    cache._redis = mock_redis
    cache._redis_checked = True

    result = await cache.get("k1")
    assert result is None
    mock_redis.get.assert_awaited_once()
    tags = _mock_metrics_client.increment.call_args.kwargs["tags"]
    assert "backend:none" in tags
    assert "outcome:miss" in tags


@pytest.mark.asyncio
async def test_close_shared_cache_clients_closes_open_redis_clients():
    cache = SharedCache(cache_name="profile", ttl_sec=60)
    mock_redis = AsyncMock()
    cache._redis = mock_redis
    cache._redis_checked = True

    await close_shared_cache_clients()

    mock_redis.aclose.assert_awaited_once()
    assert cache._redis is None
    assert cache._redis_checked is False


# ---------------------------------------------------------------------------
# _emit_metric
# ---------------------------------------------------------------------------


def test_emit_metric_swallows_metrics_client_errors():
    with patch(
        "framework.observability.metrics.MetricsClient.get",
        side_effect=RuntimeError("datadog down"),
    ):
        _emit_metric("test", hit=True, backend="redis")
        _emit_metric("test", hit=False, backend="local")
        _emit_metric("test", hit=False, backend="none")


def test_emit_metric_tags_contain_all_dimensions(_mock_metrics_client):
    _emit_metric("user_profile", hit=True, backend="redis")
    call = _mock_metrics_client.increment.call_args
    assert call.args[0] == "shared_cache"
    tags = call.kwargs["tags"]
    assert tags == ["cache:user_profile", "outcome:hit", "backend:redis"]
