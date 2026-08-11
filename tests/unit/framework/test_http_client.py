"""Unit tests for framework.llm.http_client (HTTP/2 + prewarm)."""

from __future__ import annotations

import asyncio
import builtins
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlparse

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

    monkeypatch.setattr(http_client, "_http2_available", lambda: True)
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    fake_litellm = _FakeLiteLLMModule()
    client = http_client.install_shared_http_client(fake_litellm)

    assert client is not None
    assert captured_kwargs["http2"] is True
    assert captured_kwargs["follow_redirects"] is True
    limits = captured_kwargs["limits"]
    assert limits.max_keepalive_connections == http_client._DEFAULT_KEEPALIVE
    assert limits.max_connections == http_client._DEFAULT_MAX_CONNECTIONS
    assert limits.keepalive_expiry == http_client._DEFAULT_KEEPALIVE_EXPIRY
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

    fake_litellm = _FakeLiteLLMModule()
    first = http_client.install_shared_http_client(fake_litellm)
    second = http_client.install_shared_http_client(fake_litellm)

    assert first is second
    assert instantiations == 1


@pytest.mark.asyncio
async def test_install_shared_http_client_falls_back_when_h2_missing(monkeypatch):
    captured_kwargs: list[dict] = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured_kwargs.append(kwargs)
            if kwargs.get("http2"):
                raise ImportError("h2 missing")

        async def aclose(self):
            pass

    monkeypatch.setattr(http_client, "_http2_available", lambda: True)
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    fake_litellm = _FakeLiteLLMModule()
    client = http_client.install_shared_http_client(fake_litellm)

    assert client is not None
    assert [kwargs["http2"] for kwargs in captured_kwargs] == [True, False]
    assert fake_litellm.aclient_session is client


@pytest.mark.asyncio
async def test_responses_client_wraps_the_same_pool_as_the_chat_path():
    """One pool, two call paths.

    The chat path reads ``litellm.aclient_session``; the Responses path
    only ever sees the ``AsyncHTTPHandler`` we hand it. If the handler
    held its own httpx we would be running two unrelated pools with two
    sets of limits, and prewarm would warm only one of them.
    """
    fake_litellm = _FakeLiteLLMModule()
    handler = http_client.install_shared_responses_client(fake_litellm)

    assert handler is not None
    assert handler.client is http_client._shared_client
    assert handler.client is fake_litellm.aclient_session

    await http_client.close_shared_http_client()


@pytest.mark.asyncio
async def test_responses_client_is_reused_not_rebuilt_per_request():
    """``create_response`` installs on every request; rebuilding the
    handler each time would hand LiteLLM a new object per call.
    """
    fake_litellm = _FakeLiteLLMModule()
    first = http_client.install_shared_responses_client(fake_litellm)
    second = http_client.install_shared_responses_client(fake_litellm)

    assert first is second
    assert first.client is second.client

    await http_client.close_shared_http_client()


@pytest.mark.asyncio
async def test_responses_client_follows_a_rebuilt_shared_client(monkeypatch):
    """When the OpenAI client library closes our httpx out from under us,
    ``install_shared_http_client`` rebuilds it — the Responses handler
    must bind to the replacement rather than keep serving the dead pool.
    """

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            self.is_closed = False

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    fake_litellm = _FakeLiteLLMModule()
    first = http_client.install_shared_responses_client(fake_litellm)
    assert first is not None
    first.client.is_closed = True

    second = http_client.install_shared_responses_client(fake_litellm)

    assert second is not first
    assert second.client is http_client._shared_client
    assert second.client is not first.client


@pytest.mark.asyncio
async def test_close_drops_the_responses_client():
    fake_litellm = _FakeLiteLLMModule()
    assert http_client.install_shared_responses_client(fake_litellm) is not None

    await http_client.close_shared_http_client()

    assert http_client._shared_responses_client is None


@pytest.mark.asyncio
async def test_prewarm_skips_when_no_client_installed(caplog):
    await http_client.prewarm_provider_connections()


@pytest.mark.asyncio
async def test_prewarm_issues_head_per_selected_provider(monkeypatch):
    calls: list[str] = []
    log_messages: list[str] = []

    class FakeResponse:
        status_code = 401
        http_version = "HTTP/2"

    async def fake_head(url, timeout=None):
        calls.append(url)
        return FakeResponse()

    fake_client = MagicMock()
    fake_client.head = AsyncMock(side_effect=fake_head)
    http_client._shared_client = fake_client
    monkeypatch.setattr(http_client.logger, "info", lambda message, *_, **__: log_messages.append(message))

    await http_client.prewarm_provider_connections(providers=["openai", "anthropic"])

    assert len(calls) == 2
    assert any(urlparse(u).hostname == "api.openai.com" for u in calls)
    assert any(urlparse(u).hostname == "api.anthropic.com" for u in calls)
    assert "Prewarmed openai connection" in log_messages
    assert "Prewarmed anthropic connection" in log_messages
    assert all("status=" not in message for message in log_messages)
    assert all("http_version=" not in message for message in log_messages)


@pytest.mark.asyncio
async def test_prewarm_default_warms_all_known_providers():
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

    assert len(calls) == len(http_client._PROVIDER_BASE_URLS)
    assert any("openrouter.ai" in url for url in calls)


@pytest.mark.asyncio
async def test_prewarm_explicit_openrouter_warms_provider():
    fake_client = MagicMock()
    fake_client.head = AsyncMock()
    http_client._shared_client = fake_client

    await http_client.prewarm_provider_connections(providers=["openrouter"])

    fake_client.head.assert_awaited_once()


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

    await http_client.prewarm_provider_connections(providers=["openai", "anthropic"])
    assert fake_client.head.await_count == 2


@pytest.mark.asyncio
async def test_prewarm_enforces_timeout_budget(monkeypatch):
    async def slow_head(url, timeout=None):
        await asyncio.sleep(10)

    fake_client = MagicMock()
    fake_client.head = AsyncMock(side_effect=slow_head)
    http_client._shared_client = fake_client

    await http_client.prewarm_provider_connections(
        providers=["openai", "anthropic"],
        timeout_total=0.05,
    )


@pytest.mark.asyncio
async def test_prewarm_does_not_leak_gather_exception_when_cancelled():
    """Lifespan shutdown can cancel prewarm while child tasks are in-flight.

    The actual production symptom is asyncio's runtime warning:

        ERROR:asyncio:_GatheringFuture exception was never retrieved
        future: <_GatheringFuture finished exception=CancelledError()>

    fired by the loop's exception handler when an unretrieved exception
    on a cancelled gather future is GC'd. Install a capturing exception
    handler and assert the warning never fires after a mid-warmup cancel.
    """
    import gc

    captured: list[dict] = []

    loop = asyncio.get_running_loop()
    original_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _l, ctx: captured.append(ctx))

    try:

        async def slow_head(url, timeout=None):
            await asyncio.sleep(60)
            return MagicMock()

        fake_client = MagicMock()
        fake_client.head = AsyncMock(side_effect=slow_head)
        http_client._shared_client = fake_client

        prewarm_task = asyncio.create_task(
            http_client.prewarm_provider_connections(providers=["openai", "anthropic"]),
        )
        # Yield once so the inner gather scheduled its child tasks.
        await asyncio.sleep(0)
        prewarm_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await prewarm_task

        # Force GC so any unretrieved future exceptions surface to the
        # exception handler now rather than at an arbitrary later point.
        gc.collect()
        await asyncio.sleep(0)
        gc.collect()
    finally:
        loop.set_exception_handler(original_handler)

    leaked = [ctx for ctx in captured if "exception was never retrieved" in ctx.get("message", "")]
    assert leaked == [], f"Cancelled prewarm leaked an unretrieved exception: {leaked}"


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
async def test_close_shared_http_client_clears_litellm_aclient_session(monkeypatch):
    """Close also drops ``aclient_session`` on the litellm module that
    was wired during install — anything that reads it after close
    (test harnesses, hot-reload edge cases) shouldn't get a dead
    handle.
    """

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            self.is_closed = False

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    fake_litellm = _FakeLiteLLMModule()
    http_client.install_shared_http_client(fake_litellm)
    assert fake_litellm.aclient_session is not None

    await http_client.close_shared_http_client()

    assert fake_litellm.aclient_session is None
    assert http_client._shared_client is None
    assert http_client._installed_litellm_module is None


@pytest.mark.asyncio
async def test_close_shared_http_client_is_idempotent():
    await http_client.close_shared_http_client()
    await http_client.close_shared_http_client()


@pytest.mark.asyncio
async def test_close_shared_http_client_tolerates_aclose_error():
    fake_client = MagicMock()
    fake_client.aclose = AsyncMock(side_effect=RuntimeError("boom"))
    http_client._shared_client = fake_client

    await http_client.close_shared_http_client()
    assert http_client._shared_client is None


@pytest.mark.asyncio
async def test_install_rebuilds_when_existing_client_is_closed(monkeypatch):
    """A closed shared client is the canonical failure mode the heal path
    guards against — the OpenAI client library's ``AsyncOpenAI.close()`` cascades
    into ``await self._client.aclose()`` on whatever ``http_client`` it
    was given. The next install must rebuild rather than hand back the
    dead instance.
    """
    instantiations: list[object] = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            instantiations.append(self)
            self.is_closed = False

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    fake_litellm = _FakeLiteLLMModule()
    first = http_client.install_shared_http_client(fake_litellm)
    assert first is not None

    # Simulate the OpenAI client library closing our shared client out from under us.
    first.is_closed = True

    second = http_client.install_shared_http_client(fake_litellm)
    assert second is not first
    assert len(instantiations) == 2
    assert fake_litellm.aclient_session is second


@pytest.mark.asyncio
async def test_install_after_close_clears_litellm_client_cache(monkeypatch):
    """LiteLLM caches ``AsyncOpenAI`` instances keyed by provider config and
    constructed against ``litellm.aclient_session``. When the shared httpx
    is closed, those cached clients keep handing out the dead instance and
    every subsequent chat-completion fails. The heal must drop the cache.
    """

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            self.is_closed = False

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    fake_litellm = _FakeLiteLLMModule()
    fake_litellm.in_memory_llm_clients_cache = MagicMock()
    fake_litellm.in_memory_llm_clients_cache.cache_dict = {
        "openai_chat_key": object(),
        "azure_key": object(),
    }

    first = http_client.install_shared_http_client(fake_litellm)
    assert first is not None
    first.is_closed = True

    http_client.install_shared_http_client(fake_litellm)
    assert fake_litellm.in_memory_llm_clients_cache.cache_dict == {}


@pytest.mark.asyncio
async def test_responses_client_is_none_when_litellm_drops_async_http_handler(monkeypatch):
    """Losing LiteLLM's handler must degrade to its default client, not fail the request.

    The Responses path only accepts an ``AsyncHTTPHandler``. If LiteLLM ever
    moves or removes that class, binding is impossible — the request must still
    go out on LiteLLM's own client instead of raising into the agent turn.
    """
    fake_litellm = _FakeLiteLLMModule()
    real_import = builtins.__import__

    def _hide_async_http_handler(name, *args, **kwargs):
        if name == "litellm.llms.custom_httpx.http_handler":
            raise ImportError("AsyncHTTPHandler moved")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _hide_async_http_handler)

    assert http_client.install_shared_responses_client(fake_litellm) is None
    assert http_client._shared_responses_client is None
    # The chat path is unaffected: the shared httpx is still installed.
    assert fake_litellm.aclient_session is http_client._shared_client


@pytest.mark.asyncio
async def test_responses_handler_does_not_hand_out_the_shared_pool_for_retries():
    """``create_client`` must stay LiteLLM's own, or one dropped connection closes the pool.

    LiteLLM calls ``create_client`` again inside ``post`` to build a throwaway
    single-connection client after a ``RemoteProtocolError``, then closes it in
    a ``finally``. If that returned the shared client, the ``finally`` would
    close the pool every worker is using.
    """
    fake_litellm = _FakeLiteLLMModule()
    handler = http_client.install_shared_responses_client(fake_litellm)

    assert handler is not None
    retry_client = handler.create_client(timeout=httpx.Timeout(1.0, connect=1.0), event_hooks=None)

    assert retry_client is not http_client._shared_client
    await retry_client.aclose()
    assert not http_client._shared_client.is_closed
    await http_client.close_shared_http_client()


@pytest.mark.asyncio
async def test_responses_path_warns_per_request_when_it_falls_back_to_litellms_pool(monkeypatch):
    """Degrading to LiteLLM's own pool must never be silent.

    ``client=None`` does not mean "use the default we configured" — the
    Responses handler builds its own per-provider pool with none of our limits,
    timeouts, HTTP/2 setting or prewarm. That is the exact condition this path
    exists to fix, so a request running that way has to say so.

    Asserted on the logger rather than ``caplog``: ``EnhancedLogger`` does not
    propagate to the root logger, so a caplog-based assertion passes whether or
    not the warning is ever emitted.
    """
    from framework.llm import litellm_service

    warnings: list[str] = []
    monkeypatch.setattr(litellm_service, "install_shared_responses_client", lambda _module: None)
    monkeypatch.setattr(litellm_service.logger, "warning", lambda message, **_kwargs: warnings.append(message))

    request_client = litellm_service._install_shared_http_client_for_request(path="responses_api")

    assert request_client is None
    assert any("running on LiteLLM's own HTTP client" in message for message in warnings)


@pytest.mark.asyncio
async def test_responses_path_is_quiet_when_the_shared_client_is_in_use(monkeypatch):
    """The warning must mark the degraded case only, or it stops meaning anything."""
    from framework.llm import litellm_service

    warnings: list[str] = []
    monkeypatch.setattr(litellm_service, "install_shared_responses_client", lambda _module: object())
    monkeypatch.setattr(litellm_service.logger, "warning", lambda message, **_kwargs: warnings.append(message))

    request_client = litellm_service._install_shared_http_client_for_request(path="responses_api")

    assert request_client is not None
    assert not [message for message in warnings if "running on LiteLLM's own HTTP client" in message]
