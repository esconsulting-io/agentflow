"""Encryption and pre-upgrade reader contracts; PostgreSQL owns durability proof."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from agentflow_core.execution import run_callback_registry as registry_mod
from agentflow_core.execution.run_callback_registry import (
    CallbackSecretUndecryptableError,
    clear_legacy_run_callback as clear_run_callback,
    decrypt_run_callback_secret,
    read_legacy_run_callback as read_run_callback,
    register_run_callback,
)
from agentflow_core.utils.encryption import get_encryption_service

_SECRET = "s" * 32


class _FakeRedis:
    """Minimal stand-in supporting the three commands the registry uses."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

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


def test_encrypted_callback_secret_is_bound_to_exact_run():
    encrypted = get_encryption_service().encrypt(_SECRET, associated_data=b"run-1")
    assert _SECRET not in encrypted
    assert decrypt_run_callback_secret("run-1", encrypted) == _SECRET
    with pytest.raises(CallbackSecretUndecryptableError):
        decrypt_run_callback_secret("run-2", encrypted)


async def test_registration_without_encryption_fails_before_persistence(monkeypatch):
    monkeypatch.delenv("ENCRYPTION_KEY")
    get_encryption_service.cache_clear()
    database = AsyncMock()
    monkeypatch.setattr(registry_mod, "get_database", database)
    assert not await register_run_callback("run-1", url="https://example.com/hook", secret=_SECRET)
    database.assert_not_awaited()


async def test_legacy_registration_read_is_non_consuming_and_clear_is_explicit(fake_redis):
    encrypted = get_encryption_service().encrypt(_SECRET, associated_data=b"run-1")
    expected = {"url": "https://example.com/hook", "secret_enc": encrypted}
    fake_redis.store[registry_mod._key("run-1")] = json.dumps(expected)
    assert await read_run_callback("run-1") == expected
    assert await read_run_callback("run-1") == expected
    await clear_run_callback("run-1")
    assert await read_run_callback("run-1") is None


async def test_malformed_legacy_destination_cannot_deliver(fake_redis):
    fake_redis.store[registry_mod._key("run-1")] = json.dumps({"url": "https://example.com/hook"})
    assert await read_run_callback("run-1") is None
