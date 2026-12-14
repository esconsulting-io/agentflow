"""Embedding transports, single-dispatch semantics and exact provider usage receipts."""

from typing import Any

import httpx
import litellm
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from openai import AsyncOpenAI

from framework.llm.billing.provider_receipts import provider_for_model
from framework.llm.providers.litellm_transport import configure_transport
from framework.llm.providers.openrouter import request_embeddings


class _SingleAttemptAsyncOpenAI(AsyncOpenAI):
    """OpenAI SDK client that sends each request exactly once.

    LiteLLM's OpenAI embedding path resolves ``max_retries`` as ``max_retries or DEFAULT_MAX_RETRIES``, so an
    explicit ``0`` becomes the SDK default of 2 retries, and it writes that value onto any client it is handed. The
    retry count is therefore pinned here and LiteLLM's assignment is ignored.
    """

    @property
    def max_retries(self) -> int:
        return 0

    @max_retries.setter
    def max_retries(self, _value: int) -> None:
        return None


class _SingleAttemptAsyncHTTPHandler(AsyncHTTPHandler):
    """Keep LiteLLM's HTTP embedding adapters without its connection-error redispatch."""

    def __init__(self, shared: httpx.AsyncClient | None) -> None:
        self._shared = shared
        super().__init__()
        if shared is not None:
            self.client = shared  # Mark the pool as externally owned in the SDK.

    def create_client(self, *args: Any, **kwargs: Any) -> httpx.AsyncClient:
        if self._shared is not None:
            return self._shared
        return super().create_client(*args, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> Any:
        kwargs.pop("logging_obj", None)
        stream = kwargs.pop("stream", False)
        data = kwargs.pop("data", None)
        if isinstance(data, (str, bytes)):
            kwargs["content"] = data
        elif data is not None:
            kwargs["data"] = data
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self.timeout
        request = self.client.build_request("POST", url, **kwargs)
        response = await self.client.send(request, stream=stream)
        response.raise_for_status()
        return response


async def aembedding_with_exact_provider_receipt(*, single_attempt: bool, **kwargs: Any) -> Any:
    """Keep ordinary indexing, retrieval and bounded memory calls on one admitted dispatch."""
    provider = provider_for_model(kwargs["model"])
    if provider == "openrouter":
        return await request_embeddings(kwargs)
    configure_transport()
    kwargs["num_retries"] = 0
    kwargs["max_retries"] = 0
    kwargs["cache"] = {"no-cache": True, "no-store": True}
    shared = litellm.aclient_session
    if provider == "openai":
        # The SDK reinstates its retry default on an ordinary OpenAI client.
        client = _SingleAttemptAsyncOpenAI(
            api_key=kwargs.get("api_key"), base_url=kwargs.get("api_base"), http_client=shared
        )
        try:
            return await litellm.aembedding(client=client, **kwargs)
        finally:
            if shared is None:
                await client.close()
    if provider not in {"bedrock", "cohere"} and not single_attempt:
        # Other transports may require their own provider-specific client type.
        return await litellm.aembedding(**kwargs)
    handler = _SingleAttemptAsyncHTTPHandler(shared)
    try:
        return await litellm.aembedding(client=handler, **kwargs)
    finally:
        await handler.close()
