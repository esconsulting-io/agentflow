"""Unit tests for framework.llm.http_client (HTTP/2 + prewarm)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from framework.llm import http_client

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _reset_http_client_state():
    http_client._reset_for_testing()
    yield
    http_client._reset_for_testing()


class _FakeLiteLLMModule:
    """Minimal stand-in for the litellm module — we only set aclient_session."""


@pytest.mark.asyncio
async def test_install_shared_http_client_sets_http2_and_attaches(monkeypatch):
    captured_kwargs: dict = {}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured_kwargs.update(kwargs)

        async def aclose(self):
            pass

    # Patch httpx.AsyncClient on the real httpx module (don't replace the
    # whole module — litellm imports from it at various points).
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    # Force the h2 check to pass regardless of environment.
    monkeypatch.setattr(http_client, "_check_http2_available", lambda: True)

    fake_litellm = _FakeLiteLLMModule()
    client = http_client.install_shared_http_client(fake_litellm)

    assert client is not None
    assert captured_kwargs["http2"] is True
    assert captured_kwargs["follow_redirects"] is True
    # Connection pool limits came through — we used real httpx.Limits, which
    # exposes the configured values as attributes.
    limits = captured_kwargs["limits"]
    assert limits.max_keepalive_connections == http_client._DEFAULT_KEEPALIVE
    assert limits.max_connections == http_client._DEFAULT_MAX_CONNECTIONS
    assert limits.keepalive_expiry == http_client._DEFAULT_KEEPALIVE_EXPIRY
    # Client must be attached on litellm for aclient_session routing.
    assert fake_litellm.aclient_session is client


@pytest.mark.asyncio
async def test_install_is_idempotent(monkeypatch):
    instantiations = 0

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            nonlocal instantiations
            instantiations += 1

        async def aclose(self):
            pass

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(http_client, "_check_http2_available", lambda: True)

    fake_litellm = _FakeLiteLLMModule()
    first = http_client.install_shared_http_client(fake_litellm)
    second = http_client.install_shared_http_client(fake_litellm)

    assert first is second
    assert instantiations == 1


@pytest.mark.asyncio
async def test_install_tolerates_unusual_httpx_configs(monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("bad httpx config")

    monkeypatch.setattr(httpx, "AsyncClient", boom)
    monkeypatch.setattr(http_client, "_check_http2_available", lambda: True)

    fake_litellm = _FakeLiteLLMModule()
    assert http_client.install_shared_http_client(fake_litellm) is None
    assert getattr(fake_litellm, "aclient_session", None) is None


@pytest.mark.asyncio
async def test_install_falls_back_to_http1_when_h2_missing(monkeypatch):
    captured_kwargs: dict = {}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured_kwargs.update(kwargs)

        async def aclose(self):
            pass

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(http_client, "_check_http2_available", lambda: False)

    fake_litellm = _FakeLiteLLMModule()
    client = http_client.install_shared_http_client(fake_litellm)

    assert client is not None
    assert captured_kwargs["http2"] is False


def test_check_http2_available_caches_result(monkeypatch):
    # Force the import path by resetting cached state and probing twice.
    # Both calls must agree because the module caches the first result.
    http_client._reset_for_testing()
    first = http_client._check_http2_available()
    second = http_client._check_http2_available()
    assert first == second
    # The h2 package is pinned as a litellm transitive in this repo,
    # so HTTP/2 support should always be available in the test env.
    assert first is True


@pytest.mark.asyncio
async def test_prewarm_skips_when_no_client_installed(caplog):
    # Default state — no client installed. Should be a silent no-op.
    await http_client.prewarm_provider_connections()
    # No exception raised is the contract; nothing more to assert.


@pytest.mark.asyncio
async def test_prewarm_issues_head_per_selected_provider(monkeypatch):
    calls: list[str] = []

    class FakeResponse:
        status_code = 401
        http_version = "HTTP/2"

    async def fake_head(url, timeout=None):
        calls.append(url)
        return FakeResponse()

    fake_client = MagicMock()
    fake_client.head = AsyncMock(side_effect=fake_head)
    http_client._shared_client = fake_client

    await http_client.prewarm_provider_connections(providers=["openai", "anthropic"])

    assert len(calls) == 2
    assert any("api.openai.com" in u for u in calls)
    assert any("api.anthropic.com" in u for u in calls)


@pytest.mark.asyncio
async def test_prewarm_default_warms_all_known_providers(monkeypatch):
    calls: list[str] = []

    async def fake_head(url, timeout=None):
        calls.append(url)
        resp = MagicMock()
        resp.status_code = 404
        resp.http_version = "HTTP/2"
        return resp

    fake_client = MagicMock()
    fake_client.head = AsyncMock(side_effect=fake_head)
    http_client._shared_client = fake_client

    await http_client.prewarm_provider_connections()

    # Should have warmed each provider in the module's dict.
    assert len(calls) == len(http_client._PROVIDER_BASE_URLS)


@pytest.mark.asyncio
async def test_prewarm_tolerates_individual_failures(monkeypatch):
    async def fake_head(url, timeout=None):
        if "anthropic" in url:
            raise RuntimeError("network unreachable")
        resp = MagicMock()
        resp.status_code = 401
        resp.http_version = "HTTP/2"
        return resp

    fake_client = MagicMock()
    fake_client.head = AsyncMock(side_effect=fake_head)
    http_client._shared_client = fake_client

    # Must not raise even though anthropic fails.
    await http_client.prewarm_provider_connections(providers=["openai", "anthropic"])
    assert fake_client.head.await_count == 2


@pytest.mark.asyncio
async def test_prewarm_enforces_timeout_budget(monkeypatch):
    async def slow_head(url, timeout=None):
        await asyncio.sleep(10)

    fake_client = MagicMock()
    fake_client.head = AsyncMock(side_effect=slow_head)
    http_client._shared_client = fake_client

    # Should return promptly (well under the 10s slow_head) once the 0.05s
    # budget trips the outer timeout.
    await http_client.prewarm_provider_connections(
        providers=["openai", "anthropic"],
        timeout_total=0.05,
    )


@pytest.mark.asyncio
async def test_prewarm_skips_unknown_provider_names(monkeypatch):
    fake_client = MagicMock()
    fake_client.head = AsyncMock()
    http_client._shared_client = fake_client

    await http_client.prewarm_provider_connections(providers=["not-a-real-provider"])

    fake_client.head.assert_not_awaited()


@pytest.mark.asyncio
async def test_close_shared_http_client_resets_module_state():
    fake_client = MagicMock()
    fake_client.aclose = AsyncMock()
    http_client._shared_client = fake_client

    await http_client.close_shared_http_client()

    fake_client.aclose.assert_awaited_once()
    assert http_client._shared_client is None


@pytest.mark.asyncio
async def test_close_shared_http_client_is_idempotent():
    # No client installed — should be a silent no-op.
    await http_client.close_shared_http_client()
    await http_client.close_shared_http_client()


@pytest.mark.asyncio
async def test_close_shared_http_client_tolerates_aclose_error():
    fake_client = MagicMock()
    fake_client.aclose = AsyncMock(side_effect=RuntimeError("boom"))
    http_client._shared_client = fake_client

    # Must not raise — close is best-effort.
    await http_client.close_shared_http_client()
    assert http_client._shared_client is None
