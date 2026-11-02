"""Unit tests for the per-run callback registry.

Covers the two properties that keep delivery honest: a registration is
consumed exactly once, and a registry failure degrades to no delivery rather
than to a wrong one.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from framework.utils import run_callback_registry as registry_mod
from framework.utils.run_callback_registry import (
    clear_run_callback,
    read_run_callback,
    register_run_callback,
)

pytestmark = pytest.mark.unit

_SECRET = "s" * 32


class _FakeRedis:
    """Minimal stand-in supporting the three commands the registry uses."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.expirations: dict[str, int] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value
        if ex is not None:
            self.expirations[key] = ex

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> _FakeRedis:
    redis = _FakeRedis()
    monkeypatch.setattr(registry_mod, "_get_redis", AsyncMock(return_value=redis))
    return redis


async def test_registration_round_trips(fake_redis: _FakeRedis) -> None:
    registered = await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET)

    assert registered is True
    assert await read_run_callback("run-1") == {"url": "https://example.com/hook", "secret": _SECRET}


async def test_reading_does_not_consume_the_registration(fake_redis: _FakeRedis) -> None:
    """Reading must survive a failure between the read and the outbox commit.

    Duplicate protection comes from the terminal compare-and-set, which lets
    exactly one caller observe the transition — so consuming here bought
    nothing and cost recoverability. The delivery path clears the key only
    after the outbox row is durable.
    """
    await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET)

    assert await read_run_callback("run-1") is not None
    assert await read_run_callback("run-1") is not None

    await clear_run_callback("run-1")
    assert await read_run_callback("run-1") is None


async def test_registration_expires_with_the_run_ceiling(fake_redis: _FakeRedis) -> None:
    await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET)

    assert fake_redis.expirations[registry_mod._key("run-1")] == registry_mod._TTL_SECONDS


async def test_unknown_run_has_no_callback(fake_redis: _FakeRedis) -> None:
    assert await read_run_callback("never-registered") is None


async def test_clear_discards_without_delivering(fake_redis: _FakeRedis) -> None:
    await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET)

    await clear_run_callback("run-1")

    assert await read_run_callback("run-1") is None


async def test_malformed_entry_is_discarded_rather_than_delivered(fake_redis: _FakeRedis) -> None:
    """A half-written entry must not produce an unsigned or misdirected POST."""
    fake_redis.store[registry_mod._key("run-1")] = json.dumps({"url": "https://example.com/hook"})

    assert await read_run_callback("run-1") is None


async def test_registry_failure_is_terminal_and_loud_rather_than_silently_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed registration must not look like a successful one.

    An in-process fallback would be invisible to the worker that finalises the
    run — frequently a different replica, since the stale-run reaper sweeps
    from whichever one gets there first — so it would fail in exactly the case
    it existed to cover, while looking like resilience.
    """
    counted: list[str] = []
    monkeypatch.setattr(registry_mod, "_get_redis", AsyncMock(side_effect=ConnectionError("redis down")))
    monkeypatch.setattr(registry_mod, "safe_increment", lambda name, *_args, **_kwargs: counted.append(name))

    registered = await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET)

    # The caller has to be able to tell. Reporting success here is what would
    # let the endpoint answer "accepted, stop waiting" for a run whose
    # destination was never recorded.
    assert registered is False
    assert counted == ["run_callback.register_failed"]

    monkeypatch.setattr(registry_mod, "_get_redis", AsyncMock(return_value=_FakeRedis()))
    assert await read_run_callback("run-1") is None


async def test_registration_without_a_configured_redis_reports_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """``get_shared_redis()`` returns None when Redis is unconfigured.

    That used to surface as an ``AttributeError`` on ``None`` caught by the
    same handler as a genuine Redis fault, so the most likely deployment
    mistake was reported as an anonymous failure with a NoneType traceback.
    """
    monkeypatch.setattr("framework.utils.redis_pool.get_shared_redis", AsyncMock(return_value=None))

    with pytest.raises(registry_mod.RedisUnavailableError):
        await registry_mod._get_redis()

    assert await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET) is False


async def test_registration_requires_a_run_id(fake_redis: _FakeRedis) -> None:
    with pytest.raises(ValueError, match="run_id is required"):
        await register_run_callback("", url="https://example.com/hook", secret=_SECRET)
