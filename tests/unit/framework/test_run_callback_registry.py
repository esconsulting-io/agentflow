"""Unit tests for the per-run callback registry.

Covers the two properties that keep delivery honest: a registration is
consumed exactly once, and a registry failure degrades to no delivery rather
than to a wrong one.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from framework.execution import run_callback_registry as registry_mod
from framework.execution.run_callback_registry import (
    CallbackSecretUndecryptableError,
    clear_run_callback,
    decrypt_run_callback_secret,
    read_run_callback,
    register_run_callback,
)
from framework.utils.encryption import get_encryption_service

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


@pytest.fixture(autouse=True)
def encryption_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    yield
    get_encryption_service.cache_clear()


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> _FakeRedis:
    redis = _FakeRedis()
    monkeypatch.setattr(registry_mod, "get_shared_redis", AsyncMock(return_value=redis))
    return redis


async def test_registration_stores_the_secret_encrypted_for_its_run(fake_redis: _FakeRedis) -> None:
    registered = await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET)

    assert registered is True
    stored = fake_redis.store[registry_mod._key("run-1")]
    assert _SECRET not in stored
    assert set(json.loads(stored)) == {"url", "secret_enc"}

    callback = await read_run_callback("run-1")
    assert callback is not None
    assert set(callback) == {"url", "secret_enc"}
    assert callback["url"] == "https://example.com/hook"
    assert decrypt_run_callback_secret("run-1", callback["secret_enc"]) == _SECRET


async def test_a_secret_moved_to_another_run_does_not_decrypt(fake_redis: _FakeRedis) -> None:
    await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET)
    fake_redis.store[registry_mod._key("run-2")] = fake_redis.store[registry_mod._key("run-1")]

    moved = await read_run_callback("run-2")
    assert moved is not None

    with pytest.raises(CallbackSecretUndecryptableError):
        decrypt_run_callback_secret("run-2", moved["secret_enc"])


async def test_registration_without_an_encryption_key_is_refused_and_stores_nothing(
    fake_redis: _FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counted: list[str] = []
    monkeypatch.delenv("ENCRYPTION_KEY")
    get_encryption_service.cache_clear()
    monkeypatch.setattr(registry_mod, "safe_increment", lambda name, *_args, **_kwargs: counted.append(name))

    registered = await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET)

    assert registered is False
    assert fake_redis.store == {}
    assert counted == ["run_callback.encryption_unavailable"]


async def test_a_plain_text_entry_is_still_read(fake_redis: _FakeRedis) -> None:
    fake_redis.store[registry_mod._key("run-1")] = json.dumps({"url": "https://example.com/hook", "secret": _SECRET})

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
    monkeypatch.setattr(registry_mod, "get_shared_redis", AsyncMock(side_effect=RedisConnectionError("redis down")))
    monkeypatch.setattr(registry_mod, "safe_increment", lambda name, *_args, **_kwargs: counted.append(name))

    registered = await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET)

    # The caller has to be able to tell. Reporting success here is what would
    # let the endpoint answer "accepted, stop waiting" for a run whose
    # destination was never recorded.
    assert registered is False
    assert counted == ["run_callback.register_failed"]

    monkeypatch.setattr(registry_mod, "get_shared_redis", AsyncMock(return_value=_FakeRedis()))
    assert await read_run_callback("run-1") is None


async def test_registration_without_a_configured_redis_reports_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """``get_shared_redis()`` returns None when Redis is unconfigured; that is a named error, not a NoneType one."""
    monkeypatch.setattr(registry_mod, "get_shared_redis", AsyncMock(return_value=None))

    with pytest.raises(registry_mod.RedisUnavailableError):
        await registry_mod._require_redis()

    assert await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET) is False


async def test_registration_requires_a_run_id(fake_redis: _FakeRedis) -> None:
    with pytest.raises(ValueError, match="run_id is required"):
        await register_run_callback("", url="https://example.com/hook", secret=_SECRET)
