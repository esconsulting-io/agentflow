"""One admitted embedding batch sends one provider request, including on a retryable failure."""

import httpx
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
import pytest

from agentflow_core.llm.litellm_errors import is_litellm_exception
from agentflow_core.llm.providers.embeddings import aembedding_with_exact_provider_receipt


@pytest.mark.parametrize("outcome", ["success", "unavailable", "connection_failed"])
@pytest.mark.parametrize("provider_name", ["cohere", "bedrock"])
async def test_non_openai_embedding_dispatch_uses_the_provider_once(monkeypatch, outcome, provider_name):
    requests: list[httpx.Request] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if outcome == "connection_failed":
            raise httpx.ConnectError("test connection failed", request=request)
        if outcome == "unavailable":
            return httpx.Response(503, json={"message": "test provider unavailable"})
        if provider_name == "bedrock":
            return httpx.Response(200, json={"embedding": [0.25, 0.75], "inputTextTokenCount": 2})
        return httpx.Response(
            200,
            json={
                "id": "memory-provider-test",
                "embeddings": {"float": [[0.25, 0.75]]},
                "meta": {"billed_units": {"input_tokens": 2}},
            },
        )

    def client(_self, timeout, event_hooks, **_kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(provider), timeout=timeout, event_hooks=event_hooks)

    monkeypatch.setattr(AsyncHTTPHandler, "create_client", client)
    arguments = {
        "single_attempt": outcome != "unavailable",
        "model": "cohere/embed-english-v3.0",
        "input": ["remember this fact"],
        "input_type": "search_document",
        "api_key": "test-memory-cohere-key",
        "timeout": 10.0,
        # These cases verify transport attempts even if another suite enabled LiteLLM's result cache.
        "caching": False,
    }
    if provider_name == "bedrock":
        arguments.update(
            model="bedrock/amazon.titan-embed-text-v2:0",
            aws_access_key_id="test-memory-bedrock-id",
            aws_secret_access_key="test-memory-bedrock-secret",
            aws_region_name="us-east-1",
        )
        arguments.pop("input_type")
        arguments.pop("api_key")
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as shared:
        monkeypatch.setattr("agentflow_core.llm.http_client.get_shared_http_client", lambda: shared)
        if outcome == "success":
            result = await aembedding_with_exact_provider_receipt(**arguments)
            assert result.data[0]["embedding"] == [0.25, 0.75]
        else:
            with pytest.raises(Exception) as rejected:
                await aembedding_with_exact_provider_receipt(**arguments)
            assert is_litellm_exception(rejected.value)
        assert not shared.is_closed
    assert len(requests) == 1
