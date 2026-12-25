"""Unit tests for framework.llm.http_client (HTTP/2 + prewarm)."""

from __future__ import annotations

import asyncio
import builtins
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlparse

import httpx
import pytest

from agentflow_core.llm import http_client
from agentflow_core.llm.llm_clock import LLMClock, use_llm_clock_for_testing
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.utils import http_client as owned_http


@pytest.fixture(autouse=True)
def _reset_http_client_state():
    http_client._reset_for_testing()
    yield
    http_client._reset_for_testing()


class _FakeLiteLLMModule:
    """Minimal stand-in for the litellm module — we only set aclient_session."""


@pytest.mark.parametrize("factory", [owned_http.create_http_client, owned_http.create_http2_client])
async def test_owned_http_client_bounds_io_and_closes_its_pool(factory):
    async with factory() as client:
        assert client.timeout.as_dict() == {"connect": 10.0, "read": 30.0, "write": 30.0, "pool": 30.0}
        assert client._transport._pool._max_connections == 100
        assert client._transport._pool._max_keepalive_connections == 50
        assert client.follow_redirects is False
    assert client.is_closed


async def test_owned_http_client_preserves_request_policy():
    requests = []

    async def handle(request):
        requests.append(request)
        return httpx.Response(302, headers={"location": "https://untrusted.example/"})

    async with owned_http.create_http_client(
        transport=httpx.MockTransport(handle), timeout=7, trust_env=False, follow_redirects=False
    ) as client:
        response = await client.get("https://provider.example/")
    assert response.status_code == 302
    assert [str(request.url) for request in requests] == ["https://provider.example/"]
    assert requests[0].extensions["timeout"] == {"connect": 7, "read": 7, "write": 7, "pool": 7}
    assert client.is_closed


async def test_owned_aiohttp_session_bounds_io_and_closes_its_pool():
    async with owned_http.create_http_session() as client:
        assert client.timeout.total == 30
        assert client.timeout.connect == 10
        assert client.connector.limit == 100
    assert client.closed


async def test_install_shared_http_client_falls_back_when_h2_missing(monkeypatch):
    captured_kwargs: list[dict] = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            captured_kwargs.append(kwargs)
            if kwargs.get("http2"):
                raise ImportError("h2 missing")

        async def aclose(self):
            pass

    monkeypatch.setattr(http_client, "http2_available", lambda: True)
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    fake_litellm = _FakeLiteLLMModule()
    client = http_client.install_shared_http_client(fake_litellm)

    assert client is not None
    assert [kwargs["http2"] for kwargs in captured_kwargs] == [True, False]
    assert fake_litellm.aclient_session is client


async def test_close_drops_the_responses_client():
    fake_litellm = _FakeLiteLLMModule()
    assert http_client.install_shared_responses_client(fake_litellm) is not None

    await http_client.close_shared_http_client()

    assert http_client.shared_http_pool.responses_client is None


async def test_prewarm_skips_when_no_client_installed(caplog):
    await http_client.prewarm_provider_connections()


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
    http_client.shared_http_pool.client = fake_client
    monkeypatch.setattr(http_client.logger, "info", lambda message, *_, **__: log_messages.append(message))

    await http_client.prewarm_provider_connections(providers=["openai", "anthropic"])

    assert len(calls) == 2
    assert any(urlparse(u).hostname == "api.openai.com" for u in calls)
    assert any(urlparse(u).hostname == "api.anthropic.com" for u in calls)
    assert "Prewarmed openai connection" in log_messages
    assert "Prewarmed anthropic connection" in log_messages
    assert all("status=" not in message for message in log_messages)
    assert all("http_version=" not in message for message in log_messages)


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
    http_client.shared_http_pool.client = fake_client

    await http_client.prewarm_provider_connections()

    assert len(calls) == len(http_client.PROVIDER_BASE_URLS)
    assert any("openrouter.ai" in url for url in calls)


async def test_prewarm_explicit_openrouter_warms_provider():
    fake_client = MagicMock()
    fake_client.head = AsyncMock()
    http_client.shared_http_pool.client = fake_client

    await http_client.prewarm_provider_connections(providers=["openrouter"])

    fake_client.head.assert_awaited_once()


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
    http_client.shared_http_pool.client = fake_client

    await http_client.prewarm_provider_connections(providers=["openai", "anthropic"])
    assert fake_client.head.await_count == 2


async def test_prewarm_enforces_timeout_budget(monkeypatch):
    async def slow_head(url, timeout=None):
        await asyncio.Event().wait()

    fake_client = MagicMock()
    fake_client.head = AsyncMock(side_effect=slow_head)
    http_client.shared_http_pool.client = fake_client

    await http_client.prewarm_provider_connections(
        providers=["openai", "anthropic"],
        timeout_total=0.05,
    )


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
            await asyncio.Event().wait()
            return MagicMock()

        fake_client = MagicMock()
        fake_client.head = AsyncMock(side_effect=slow_head)
        http_client.shared_http_pool.client = fake_client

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


async def test_prewarm_skips_unknown_provider_names(monkeypatch):
    fake_client = MagicMock()
    fake_client.head = AsyncMock()
    http_client.shared_http_pool.client = fake_client

    await http_client.prewarm_provider_connections(providers=["not-a-real-provider"])

    fake_client.head.assert_not_awaited()


async def test_close_shared_http_client_resets_module_state():
    fake_client = MagicMock()
    fake_client.aclose = AsyncMock()
    http_client.shared_http_pool.client = fake_client

    await http_client.close_shared_http_client()

    fake_client.aclose.assert_awaited_once()
    assert http_client.shared_http_pool.client is None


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
    assert http_client.shared_http_pool.client is None
    assert http_client.shared_http_pool.litellm_module is None


async def test_close_shared_http_client_clears_cached_litellm_clients(monkeypatch):
    """A normal shutdown must not leave AsyncOpenAI bound to the dead pool."""

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            self.is_closed = False

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    fake_litellm = _FakeLiteLLMModule()
    fake_litellm.in_memory_llm_clients_cache = MagicMock()
    http_client.install_shared_http_client(fake_litellm)

    await http_client.close_shared_http_client()

    fake_litellm.in_memory_llm_clients_cache.flush_cache.assert_called_once_with()


async def test_close_shared_http_client_is_idempotent():
    await http_client.close_shared_http_client()
    await http_client.close_shared_http_client()


async def test_close_shared_http_client_tolerates_aclose_error():
    fake_client = MagicMock()
    fake_client.aclose = AsyncMock(side_effect=RuntimeError("boom"))
    http_client.shared_http_pool.client = fake_client

    await http_client.close_shared_http_client()
    assert http_client.shared_http_pool.client is None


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

    first = http_client.get_shared_http_client()
    assert http_client.install_shared_http_client(fake_litellm) is first
    assert fake_litellm.aclient_session is first
    first.is_closed = True

    replacement = http_client.get_shared_http_client()
    assert replacement is not first
    assert fake_litellm.aclient_session is replacement
    assert fake_litellm.in_memory_llm_clients_cache.cache_dict == {}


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
    assert http_client.shared_http_pool.responses_client is None
    # The chat path is unaffected: the shared httpx is still installed.
    assert fake_litellm.aclient_session is http_client.shared_http_pool.client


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

    assert retry_client is not http_client.shared_http_pool.client
    await retry_client.aclose()
    assert not http_client.shared_http_pool.client.is_closed
    await http_client.close_shared_http_client()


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

    warnings: list[str] = []
    monkeypatch.setattr(litellm_transport, "install_shared_responses_client", lambda _module: None)
    monkeypatch.setattr(litellm_transport.logger, "warning", lambda message, **_kwargs: warnings.append(message))

    request_client = litellm_transport.shared_request_client(path="responses_api")

    assert request_client is None
    assert any("running on LiteLLM's own HTTP client" in message for message in warnings)


def test_generic_chat_path_warns_when_handler_falls_back_to_litellm(monkeypatch):

    warnings: list[str] = []
    monkeypatch.setattr(litellm_transport, "install_shared_http_client", lambda _module: object())
    monkeypatch.setattr(litellm_transport, "install_shared_responses_client", lambda _module: None)
    monkeypatch.setattr(litellm_transport.logger, "warning", lambda message, **_kwargs: warnings.append(message))

    request_client = litellm_transport.shared_request_client(
        path="chat_completion",
        model="anthropic/claude-sonnet-4-6",
    )

    assert request_client is None
    assert any("generic provider" in message for message in warnings)


def test_metadata_only_provider_chunk_is_not_first_token():
    from agentflow_core.llm.stream_protocol import _chunk_has_model_payload

    assert not _chunk_has_model_payload(
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(role="assistant", content=None))])
    )
    assert _chunk_has_model_payload(SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="answer"))]))


@pytest.mark.parametrize(
    ("model", "expects_handler"),
    [
        ("anthropic/claude-sonnet-4-6", True),
        ("gemini/gemini-3.1-pro-preview", True),
        ("vertex_ai/gemini-3.1-pro-preview", True),
        ("openai/gpt-5.4", False),
        ("bedrock/anthropic.claude-3", False),
    ],
)
def test_chat_path_only_injects_handler_for_generic_http_providers(monkeypatch, model, expects_handler):

    raw_client = object()
    handler = object()
    monkeypatch.setattr(litellm_transport, "install_shared_http_client", lambda _module: raw_client)
    monkeypatch.setattr(litellm_transport, "install_shared_responses_client", lambda _module: handler)

    request_client = litellm_transport.shared_request_client(
        path="chat_completion",
        model=model,
    )

    assert request_client is (handler if expects_handler else None)


async def test_responses_path_is_quiet_when_the_shared_client_is_in_use(monkeypatch):
    """The warning must mark the degraded case only, or it stops meaning anything."""

    warnings: list[str] = []
    monkeypatch.setattr(litellm_transport, "install_shared_responses_client", lambda _module: object())
    monkeypatch.setattr(litellm_transport.logger, "warning", lambda message, **_kwargs: warnings.append(message))

    request_client = litellm_transport.shared_request_client(path="responses_api")

    assert request_client is not None
    assert not [message for message in warnings if "running on LiteLLM's own HTTP client" in message]


async def test_wire_timing_hooks_split_local_work_from_provider_wait():
    """The hooks must time a real request through the real client.

    Asserting only that ``event_hooks`` is populated would pass even if the
    hooks never fired or wrote nothing, so this drives an actual request and
    checks the recorded stamps bracket a known-duration response.
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"",
            headers={
                "x-request-id": "req_eof",
                "content-type": "text/event-stream",
                "authorization": "Bearer never-record-response-secret",
            },
        )

    client = http_client.build_async_client(http2=False)
    client._transport = httpx.MockTransport(handler)
    try:
        with http_client.capture_request_timing() as timing:
            await client.get("https://api.openai.com/v1/models")
    finally:
        await client.aclose()

    assert "dispatched_at" in timing
    assert "headers_at" in timing
    assert timing["headers_at"] >= timing["dispatched_at"]
    assert timing["first_http_status"] == 200
    assert timing["first_provider_request_id"] == "req_eof"
    assert timing["first_content_type"] == "text/event-stream"
    assert set(timing) == {
        "dispatched_at",
        "headers_at",
        "first_http_status",
        "first_provider_request_id",
        "first_content_type",
    }
    assert "never-record-response-secret" not in str(timing)


async def test_wire_timing_records_nothing_outside_a_capture_block():
    """No capture block means no record — the hooks must not write globally."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    client = http_client.build_async_client(http2=False)
    client._transport = httpx.MockTransport(handler)
    try:
        await client.get("https://api.openai.com/v1/models")
    finally:
        await client.aclose()

    assert http_client._request_timing.get() is None


async def test_concurrent_captures_do_not_cross_contaminate():
    """Each in-flight LLM call must see only its own stamps."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    client = http_client.build_async_client(http2=False)
    client._transport = httpx.MockTransport(handler)

    async def issue(path: str) -> http_client.RequestTiming:
        with http_client.capture_request_timing() as timing:
            await client.get(f"https://api.openai.com/v1/{path}")
            return timing

    try:
        slow, fast = await asyncio.gather(issue("slow"), issue("fast"))
    finally:
        await client.aclose()

    assert slow["headers_at"] >= slow["dispatched_at"]
    assert fast["headers_at"] >= fast["dispatched_at"]


def test_provider_open_timing_splits_local_work_from_provider_wait():
    """The split is what decides where to optimize, so it must be arithmetic,
    not a guess: pre-dispatch is ours to fix, provider TTFB is not."""
    from agentflow_core.llm import litellm_service

    started = 100.0
    span: dict = {"_started_perf": started}
    # 300ms of LiteLLM/local work, then 700ms waiting on the provider.
    timing = {
        "dispatched_at": started + 0.3,
        "headers_at": started + 1.0,
        "first_http_status": 200,
        "first_provider_request_id": "req_eof",
        "first_content_type": "text/event-stream",
    }
    with use_llm_clock_for_testing(LLMClock(perf_counter=lambda: started + 1.1)):
        litellm_service._record_provider_open_timing(span, timing)

    result = span["result"]
    assert result["pre_dispatch_ms"] == 300.0
    assert result["provider_ttfb_ms"] == 700.0
    assert result["total_ms"] >= result["pre_dispatch_ms"] + result["provider_ttfb_ms"]
    assert result["first_http_status"] == 200
    assert result["first_provider_request_id"] == "req_eof"
    assert result["first_content_type"] == "text/event-stream"


def test_provider_open_timing_omits_unmeasured_legs():
    """A hook that never fired must read as unknown, never as zero."""
    from agentflow_core.llm import litellm_service

    started = 100.0
    span: dict = {"_started_perf": started}
    with use_llm_clock_for_testing(LLMClock(perf_counter=lambda: started + 1.1)):
        litellm_service._record_provider_open_timing(span, {})

    result = span["result"]
    assert "total_ms" in result
    assert "pre_dispatch_ms" not in result
    assert "provider_ttfb_ms" not in result


def test_provider_open_timing_is_a_noop_without_a_span():
    """Non-diagnostic requests must not pay for, or crash on, the split."""
    from agentflow_core.llm import litellm_service

    litellm_service._record_provider_open_timing(None, {"dispatched_at": 1.0, "headers_at": 2.0})


def test_transport_debug_uses_accepted_startup_setting_not_later_environment(monkeypatch):
    monkeypatch.setattr(litellm_transport, "install_shared_responses_client", lambda _module: None)
    monkeypatch.setattr(litellm_transport.litellm, "set_verbose", True)
    monkeypatch.setattr(litellm_transport, "LITELLM_DEBUG", False)
    monkeypatch.setenv("LITELLM_DEBUG", "1")
    litellm_transport.configure_transport()
    assert litellm_transport.litellm.set_verbose is False
    monkeypatch.setattr(litellm_transport, "LITELLM_DEBUG", True)
    monkeypatch.setenv("LITELLM_DEBUG", "0")
    litellm_transport.configure_transport()
    assert litellm_transport.litellm.set_verbose is True


@pytest.mark.parametrize("operation", ["chat", "responses", "rerank"])
async def test_sdk_dispatch_configures_transport_and_reuses_native_first_pool(monkeypatch, operation):
    from agentflow_core.config.settings import LITELLM_TIMEOUT
    from agentflow_core.llm.litellm_service import LiteLLMService
    from agentflow_core.llm.providers.chat import ChatRequest
    from agentflow_core.llm.providers.selection import chat_adapter_for_model

    LiteLLMService()
    assert http_client.shared_http_pool.client is None
    assert http_client.shared_http_pool.responses_client is None
    seen = []

    async def provider(request):
        seen.append(request.url.path)
        assert litellm_transport.litellm.request_timeout == LITELLM_TIMEOUT
        assert litellm_transport.litellm.suppress_debug_info is True
        assert litellm_transport.litellm.aclient_session is client
        if operation == "chat":
            return httpx.Response(
                200,
                json={
                    "id": "chat-local",
                    "choices": [
                        {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                    ],
                },
            )
        if operation == "responses":
            return httpx.Response(
                200,
                json={
                    "id": "resp-local",
                    "created_at": 1795968000,
                    "object": "response",
                    "status": "completed",
                    "output": [
                        {
                            "id": "msg-local",
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "ok", "annotations": []}],
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "rerank-local",
                "results": [{"index": 0, "relevance_score": 0.9}],
                "meta": {"billed_units": {"search_units": 1}},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        monkeypatch.setattr(http_client, "build_async_client", lambda **_kwargs: client)
        native = chat_adapter_for_model("anthropic/claude-sonnet-4-6")
        assert native.request_client("anthropic/claude-sonnet-4-6") is client
        assert http_client.shared_http_pool.responses_client is None
        monkeypatch.setattr(litellm_transport.litellm, "request_timeout", -1)
        if operation == "chat":
            adapter = litellm_transport.LiteLLMChatAdapter()
            result = await adapter.complete(
                ChatRequest(
                    "openai/gpt-4.1-mini",
                    {
                        "model": "openai/gpt-4.1-mini",
                        "messages": [{"role": "user", "content": "hello"}],
                        "api_key": "local-key",
                        "api_base": "https://fixture.invalid/v1",
                        "timeout": 7,
                    },
                    client=adapter.request_client("openai/gpt-4.1-mini"),
                )
            )
            assert result.choices[0].message.content == "ok"
        elif operation == "responses":
            result = await litellm_transport.send_response(
                {
                    "model": "openai/gpt-4.1-mini",
                    "input": "hello",
                    "api_key": "local-key",
                    "api_base": "https://fixture.invalid/v1",
                    "timeout": 7,
                },
                client=litellm_transport.shared_request_client(path="responses_api"),
            )
            assert result.output[0]["content"][0]["text"] == "ok"
        else:
            result = await litellm_transport.send_rerank(
                {
                    "model": "cohere/rerank-v3.5",
                    "query": "hello",
                    "documents": ["hello"],
                    "api_key": "local-key",
                    "api_base": "https://fixture.invalid/v2/rerank",
                    "timeout": 7,
                }
            )
            assert result.results[0]["index"] == 0
        assert not client.is_closed
        assert len(seen) == 1


async def test_startup_prewarm_creates_the_native_pool_without_an_sdk_handler(monkeypatch):
    from agentflow_core.app.lifespan import _prewarm_llm_providers
    from agentflow_core.llm.litellm_service import LiteLLMService

    sent = []

    async def provider(request):
        sent.append((request.method, str(request.url)))
        return httpx.Response(401)

    LiteLLMService()
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        monkeypatch.setattr(http_client, "build_async_client", lambda **_kwargs: client)
        monkeypatch.setattr(http_client, "PROVIDER_BASE_URLS", {"fixture": "https://fixture.invalid"})
        await _prewarm_llm_providers()
        assert sent == [("HEAD", "https://fixture.invalid")]
        assert http_client.get_shared_http_client() is client
        assert http_client.shared_http_pool.responses_client is None and not client.is_closed
