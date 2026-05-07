from __future__ import annotations

import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context, current_tenant_id
from framework.database.connection import set_current_tenant
from framework.services.tenant_external_api_key_service import (
    TenantExternalApiKeyService,
    normalize_external_api_key_provider,
    resolve_external_api_key,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _clear_context():
    clear_context()
    yield
    clear_context()


@pytest.mark.asyncio
async def test_resolve_api_key_prefers_tenant_key_over_platform_env(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock(return_value="tenant-pplx")
    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-pplx")

    resolved = await service.resolve_api_key("tenant-a", "perplexity")

    assert resolved == "tenant-pplx"
    service._get_tenant_key.assert_awaited_once_with("tenant-a", "perplexity")


@pytest.mark.asyncio
async def test_resolve_api_key_falls_back_to_platform_env_when_tenant_key_missing(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock(return_value=None)
    monkeypatch.setenv("X_BEARER_TOKEN", "platform-x")

    resolved = await service.resolve_api_key("tenant-a", "x")

    assert resolved == "platform-x"
    service._get_tenant_key.assert_awaited_once_with("tenant-a", "x_bearer_token")


@pytest.mark.asyncio
async def test_resolve_api_key_does_not_fall_back_when_tenant_key_lookup_fails(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock(side_effect=RuntimeError("tenant key cannot be decrypted"))
    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-pplx")

    with pytest.raises(RuntimeError, match="tenant key cannot be decrypted"):
        await service.resolve_api_key("tenant-a", "perplexity")

    service._get_tenant_key.assert_awaited_once_with("tenant-a", "perplexity")


@pytest.mark.asyncio
async def test_resolve_api_key_uses_platform_env_without_tenant(monkeypatch):
    service = TenantExternalApiKeyService()
    service._get_tenant_key = AsyncMock()
    monkeypatch.setenv("THEIRSTACK_API_KEY", "platform-theirstack")

    resolved = await service.resolve_api_key(None, "theirstack")

    assert resolved == "platform-theirstack"
    service._get_tenant_key.assert_not_awaited()


class _TenantKeyQueryResult:
    def __init__(self, config):
        self._config = config

    def scalar_one_or_none(self):
        return self._config


class _TenantKeySession:
    def __init__(self, config):
        self._config = config

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False

    async def execute(self, _statement):
        return _TenantKeyQueryResult(self._config)


class _TenantKeyDatabase:
    def __init__(self, config):
        self._config = config

    def async_session_factory(self):
        return _TenantKeySession(self._config)


class _BrokenEncryption:
    def decrypt(self, _encrypted_api_key):
        raise ValueError("invalid ciphertext")


@pytest.mark.asyncio
async def test_fetch_tenant_key_decryption_failure_fails_closed(monkeypatch):
    service = TenantExternalApiKeyService()
    service._encryption = _BrokenEncryption()
    config = SimpleNamespace(encrypted_api_key="ciphertext")

    @contextlib.asynccontextmanager
    async def fake_database_for_tenant(_tenant_id):
        yield _TenantKeyDatabase(config)

    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-pplx")
    service._database_for_tenant = fake_database_for_tenant

    with pytest.raises(RuntimeError, match="could not be decrypted"):
        await service.resolve_api_key("tenant-a", "perplexity")

    assert service._key_cache == {}


@pytest.mark.asyncio
async def test_resolve_external_api_key_uses_tool_context_tenant():
    service = AsyncMock()
    service.resolve_api_key = AsyncMock(return_value="tenant-key")
    current_tenant_id.set("tenant-a")

    with patch(
        "framework.services.tenant_external_api_key_service.get_tenant_external_api_key_service",
        return_value=service,
    ):
        resolved = await resolve_external_api_key("technology_checker")

    assert resolved == "tenant-key"
    service.resolve_api_key.assert_awaited_once_with("tenant-a", "technology_checker")


@pytest.mark.asyncio
async def test_resolve_external_api_key_falls_back_to_database_tenant_context():
    service = AsyncMock()
    service.resolve_api_key = AsyncMock(return_value="tenant-key")
    set_current_tenant("tenant-b")

    with patch(
        "framework.services.tenant_external_api_key_service.get_tenant_external_api_key_service",
        return_value=service,
    ):
        resolved = await resolve_external_api_key("perplexity")

    assert resolved == "tenant-key"
    service.resolve_api_key.assert_awaited_once_with("tenant-b", "perplexity")


def test_normalize_external_api_key_provider_rejects_unknown_provider():
    with pytest.raises(ValueError, match="Unsupported external API key provider"):
        normalize_external_api_key_provider("internal_api_token")


def test_normalize_external_api_key_provider_accepts_env_var_style_aliases():
    assert normalize_external_api_key_provider("PERPLEXITY_API_KEY") == "perplexity"
    assert normalize_external_api_key_provider("NEWS_API_KEY") == "newsapi"
