"""A rejected native request keeps its spend evidence even when cleanup fails."""

import httpx
import pytest

from agentflow_core.llm.providers.errors import ProviderRateLimitError, provider_rejection_proves_no_spend
from agentflow_core.llm.providers.http import open_provider_response


@pytest.mark.asyncio
async def test_rejected_response_closes_owned_client_even_if_response_cleanup_fails():
    class BrokenClose(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"rejected"

        async def aclose(self):
            raise OSError("response cleanup failed")

    async def reject(request):
        return httpx.Response(429, stream=BrokenClose())

    client = httpx.AsyncClient(transport=httpx.MockTransport(reject))
    with pytest.raises(ProviderRateLimitError) as rejected:
        await open_provider_response(
            client,
            lambda transport: transport.build_request("POST", "https://fixture.invalid/messages"),
            provider="Fixture",
            stream=True,
            owns_client=True,
        )
    assert client.is_closed
    assert provider_rejection_proves_no_spend(rejected.value)


@pytest.mark.asyncio
async def test_pre_send_observer_failure_proves_no_spend_and_closes_owned_client():
    from agentflow_core.llm.providers.errors import ProviderRequestNotSent

    async def must_not_send(request):
        pytest.fail("A failed pre-send observer must not dispatch")

    async def failed_observer(snapshot):
        assert snapshot.body == {"model": "fixture"}
        assert not hasattr(snapshot, "headers")
        raise ProviderRequestNotSent("local persistence unavailable before HTTP")

    client = httpx.AsyncClient(transport=httpx.MockTransport(must_not_send))
    with pytest.raises(ProviderRequestNotSent) as rejected:
        await open_provider_response(
            client,
            lambda transport: transport.build_request(
                "POST", "https://fixture.invalid/messages", json={"model": "fixture"}
            ),
            provider="Fixture",
            stream=False,
            owns_client=True,
            before_send=failed_observer,
        )
    assert client.is_closed
    assert provider_rejection_proves_no_spend(rejected.value)


async def test_native_http_timeout_keeps_category_without_replaying_an_accepted_stream():
    from agentflow_core.agent_chat_error_classifier import classify_agent_chat_error
    from agentflow_core.llm.provider_stream import _read_provider_stream_chunk
    from agentflow_core.llm.providers.errors import ProviderAcceptedStreamError, interactive_retryable_errors

    async def timeout(request):
        raise httpx.ReadTimeout("provider read timed out", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(timeout))
    with pytest.raises(interactive_retryable_errors()) as rejected:
        await open_provider_response(
            client,
            lambda transport: transport.build_request("POST", "https://fixture.invalid/messages"),
            provider="Fixture",
            stream=True,
            owns_client=True,
        )
    assert client.is_closed
    assert classify_agent_chat_error(exc=rejected.value)["error_category"] == "provider_timeout"
    assert not provider_rejection_proves_no_spend(rejected.value)

    async def interrupted():
        raise rejected.value
        yield  # pragma: no cover - makes this a provider async iterator

    with pytest.raises(ProviderAcceptedStreamError) as accepted:
        await _read_provider_stream_chunk(interrupted(), provider_accepted=True)
    classification = classify_agent_chat_error(exc=accepted.value)
    assert classification["error_category"] == "charge_unknown"
    assert classification["retryable"] is False
    assert not provider_rejection_proves_no_spend(accepted.value)


async def test_native_redirect_cannot_create_a_second_dispatch_on_a_shared_client(monkeypatch):
    from agentflow_core.llm import http_client
    from agentflow_core.llm.providers.errors import ProviderRequestError

    seen = []
    real_client = httpx.AsyncClient

    def provider(request):
        seen.append(request.url.path)
        return httpx.Response(307, headers={"location": "/other", "set-cookie": "routing=local; Path=/"})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **options: real_client(transport=httpx.MockTransport(provider), **options)
    )
    async with http_client.build_async_client(http2=False) as client:
        with pytest.raises(ProviderRequestError) as error:
            await open_provider_response(
                client,
                lambda transport: transport.build_request("POST", "https://fixture.invalid/messages"),
                provider="Fixture",
                stream=False,
            )
        assert error.value.status_code == 307
        assert seen == ["/messages"]
        assert "cookie" not in client.build_request("POST", "https://fixture.invalid/messages").headers


@pytest.mark.parametrize(
    ("model", "header"),
    [
        ("anthropic/claude-sonnet-4-6", "x-api-key"),
        ("openrouter/anthropic/claude-sonnet-4.6", "aUtHoRiZaTiOn"),
        ("xai/grok-4", "Authorization"),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_native_credentials_cannot_be_replaced_by_extra_headers(model, header, stream):
    from agentflow_core.llm.providers.chat import ChatRequest
    from agentflow_core.llm.providers.errors import ProviderRequestNotSent
    from agentflow_core.llm.providers.selection import chat_adapter_for_model

    async def must_not_send(request):
        pytest.fail("An alternate credential must not dispatch under the resolved payer")

    captured = []

    async def capture(snapshot):
        captured.append(snapshot)

    async with httpx.AsyncClient(transport=httpx.MockTransport(must_not_send)) as client:
        request = ChatRequest(
            model,
            {
                "api_key": "resolved-private-key",
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 20,
                "extra_headers": {header: "different-private-key"},
            },
            client=client,
            before_send=capture,
        )
        adapter = chat_adapter_for_model(model)
        with pytest.raises(ProviderRequestNotSent, match="credential header") as rejected:
            await (adapter.open_stream(request) if stream else adapter.complete(request))
        assert provider_rejection_proves_no_spend(rejected.value)
        assert "private-key" not in str(rejected.value)
        assert captured == []


@pytest.mark.parametrize("operation", ["decision", "embedding"])
@pytest.mark.parametrize("credential_header", ["authorization", "X-API-Key", None])
async def test_native_openrouter_operations_keep_the_resolved_account(monkeypatch, operation, credential_header):
    from agentflow_core.llm.providers import openrouter
    from agentflow_core.llm.providers.errors import ProviderRequestNotSent

    sent = []

    def respond(request):
        sent.append(request)
        assert request.headers.get_list("authorization") == ["Bearer resolved-private-key"]
        assert request.headers["HTTP-Referer"] == "https://fixture.invalid"
        return httpx.Response(
            200,
            json={
                "id": "operation-1",
                "model": "fixture",
                "data": [{"index": 0, "embedding": [0.5, 1.0]}],
                "usage": {"prompt_tokens": 2, "cost": 0},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(openrouter, "get_shared_http_client", lambda: client)
        headers = {"HTTP-Referer": "https://fixture.invalid"}
        if credential_header is not None:
            headers[credential_header] = "alternate-private-key"
        credentials = {"api_key": "resolved-private-key", "extra_headers": headers}

        async def dispatch():
            if operation == "decision":
                return await openrouter.request_decision(
                    model="openrouter/fixture", state="fixture", questions={}, credentials=credentials
                )
            return await openrouter.request_embeddings(
                {**credentials, "model": "openrouter/fixture", "input": ["fixture"]}
            )

        if credential_header is not None:
            with pytest.raises(ProviderRequestNotSent, match="credential header") as rejected:
                await dispatch()
            assert provider_rejection_proves_no_spend(rejected.value)
            assert "private-key" not in str(rejected.value)
            assert sent == []
        else:
            result = await dispatch()
            assert [request.url.path for request in sent] == [
                "/api/alpha/decisions" if operation == "decision" else "/api/v1/embeddings"
            ]
            if operation == "embedding":
                assert result.data == [{"index": 0, "embedding": [0.5, 1.0]}]


@pytest.mark.parametrize(
    "model", ["anthropic/claude-sonnet-4-6", "openrouter/anthropic/claude-sonnet-4.6", "xai/grok-4"]
)
async def test_unread_native_stream_close_releases_response_and_preserves_shared_client(model):
    from agentflow_core.llm.providers.chat import ChatRequest
    from agentflow_core.llm.providers.selection import chat_adapter_for_model

    class Body(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            pytest.fail("Closing an unread accepted stream must not consume a provider event")
            yield b""

        async def aclose(self):
            self.closed = True

    body = Body()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)
        )
    ) as client:
        stream = await chat_adapter_for_model(model).open_stream(
            ChatRequest(
                model,
                {
                    "api_key": "resolved-key",
                    "messages": [{"role": "user", "content": "hello"}],
                    "max_tokens": 20,
                },
                client=client,
            )
        )
        await stream.aclose()
        assert body.closed
        assert not client.is_closed


@pytest.mark.parametrize(
    "parameters",
    [
        {"extra_body": None},
        {"extra_headers": []},
        {"extra_headers": {"x-tenant": 2}},
        {"base_url": None},
        {"base_url": " https://api.x.ai/v1"},
    ],
)
def test_chat_transport_rejects_malformed_local_shape_before_dispatch(parameters):
    from agentflow_core.llm.providers.chat import ChatRequest
    from agentflow_core.llm.providers.errors import ProviderRequestNotSent

    with pytest.raises(ProviderRequestNotSent) as rejected:
        ChatRequest("xai/grok-4", parameters)
    assert provider_rejection_proves_no_spend(rejected.value)
