"""LiteLLM and OpenAI SDK clients that send each embedding request exactly once."""

from typing import Any

import httpx
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from openai import AsyncOpenAI


class SingleAttemptAsyncOpenAI(AsyncOpenAI):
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


class SingleAttemptAsyncHTTPHandler(AsyncHTTPHandler):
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
