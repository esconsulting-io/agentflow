"""Native xAI chat transport retaining exact provider ticks through streaming."""

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from copy import deepcopy
import json
from typing import cast

import httpx
from httpx_sse import EventSource, SSEError

from agentflow_core.config import environment as envvars
from agentflow_core.llm.billing.provider_receipts import ProviderBillingEvidence
from agentflow_core.llm.providers.chat import (
    ChatOutput,
    ChatRequest,
    ChatStream,
    NativeChatTransport,
    project_chat_output,
)
from agentflow_core.llm.providers.errors import ProviderRequestNotSent, ProviderTransportError
from agentflow_core.llm.providers.http import ProviderHTTPResponse, open_provider_response, provider_auth_headers

_GENERATION_PARAMETERS = {
    "messages",
    "temperature",
    "tools",
    "tool_choice",
    "response_format",
    "max_tokens",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
    "stop",
    "seed",
    "user",
    "reasoning_effort",
    "service_tier",
    "stream_options",
    "parallel_tool_calls",
    "logprobs",
    "top_logprobs",
}


def _decode(raw: str | bytes, response: httpx.Response, *, stream: bool) -> ChatOutput:
    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        raise ProviderTransportError("xAI returned invalid chat JSON") from None
    if not isinstance(body, dict) or body.get("error") is not None:
        raise ProviderTransportError("xAI reported a generation failure")
    choices = body.get("choices")
    if not isinstance(choices, list) or (not choices and not (stream and isinstance(body.get("usage"), dict))):
        raise ProviderTransportError("xAI returned a malformed chat response")
    for choice in choices:
        if not isinstance(choice, dict) or choice.get("finish_reason") == "error":
            raise ProviderTransportError("xAI reported a generation failure")
        if not isinstance(choice.get("delta" if stream else "message"), dict):
            raise ProviderTransportError("xAI omitted the chat message")
    original_usage = deepcopy(body.get("usage"))
    usage = body.get("usage")
    if isinstance(usage, dict):
        details = usage.get("completion_tokens_details")
        reasoning = details.get("reasoning_tokens", 0) if isinstance(details, dict) else 0
        prompt, completion, total = (usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens"))
        # xAI may report reasoning separately while including it in total_tokens.
        # Fold only the exact documented equation; never infer a missing count.
        if (
            all(type(value) is int and value >= 0 for value in (prompt, completion, total, reasoning))
            and reasoning
            and total == cast(int, prompt) + cast(int, completion) + cast(int, reasoning)
        ):
            usage["completion_tokens"] = cast(int, completion) + cast(int, reasoning)
    output = project_chat_output(body)
    output.billing_evidence = ProviderBillingEvidence(
        original_usage=original_usage,
        response_headers={
            key: response.headers[key] for key in ("x-request-id", "request-id") if key in response.headers
        },
    )
    return output


class _XAIStream:
    def __init__(self, opened: ProviderHTTPResponse):
        self._opened = opened
        self._events = self._read()

    def __aiter__(self) -> AsyncIterator[ChatOutput]:
        return self._events

    async def _read(self) -> AsyncGenerator[ChatOutput, None]:
        try:
            async with aclosing(EventSource(self._opened.response).aiter_sse()) as events:
                async for event in events:
                    if event.data == "[DONE]":
                        return
                    if event.data:
                        yield _decode(event.data, self._opened.response, stream=True)
            raise ProviderTransportError("xAI stream ended before the completion marker")
        except (httpx.RequestError, SSEError):
            raise ProviderTransportError("xAI stream was interrupted") from None
        finally:
            await self._opened.aclose()

    async def aclose(self) -> None:
        try:
            await self._events.aclose()
        finally:
            await self._opened.aclose()


class XAIChatAdapter(NativeChatTransport):
    async def _send(self, request: ChatRequest, *, stream: bool) -> ProviderHTTPResponse:
        client, params = request.client, request.parameters
        if not isinstance(client, httpx.AsyncClient) or not params.get("api_key"):
            raise ProviderRequestNotSent("xAI requires the shared HTTP client and a resolved API key")
        request.require_supported_parameters(
            "xAI",
            _GENERATION_PARAMETERS
            | {
                "model",
                "stream",
                "api_key",
                "base_url",
                "api_base",
                "extra_headers",
                "timeout",
                "extra_body",
                "allowed_openai_params",
            },
        )
        body = {key: params[key] for key in _GENERATION_PARAMETERS if key in params and params[key] is not None}
        if not stream:
            body.pop("stream_options", None)
        extra = params.get("extra_body", {})
        if duplicated := extra.keys() & (_GENERATION_PARAMETERS | {"model", "stream"}):
            raise ProviderRequestNotSent(f"xAI extra_body conflicts with {', '.join(sorted(duplicated))}")
        body.update(extra)
        body.update(model=request.model.removeprefix("xai/"), stream=stream)
        headers = provider_auth_headers(
            params.get("extra_headers", {}), name="Authorization", value=f"Bearer {params['api_key']}"
        )
        if stream:
            headers["Accept"] = "text/event-stream"
        if "base_url" in params and "api_base" in params:
            raise ProviderRequestNotSent("xAI requires a single API base URL")
        # Preserve the installation endpoint identity previously resolved by the SDK.
        base_url = params.get("base_url") or params.get("api_base") or envvars.XAI_API_BASE.get("https://api.x.ai/v1")
        url = base_url.rstrip("/") + "/chat/completions"
        options = {"timeout": params["timeout"]} if "timeout" in params else {}
        return await open_provider_response(
            client,
            lambda http: http.build_request("POST", url, json=body, headers=headers, **options),
            provider="xAI",
            stream=stream,
            before_send=request.before_send,
        )

    async def complete(self, request: ChatRequest) -> ChatOutput:
        opened = await self._send(request, stream=False)
        try:
            return _decode(opened.response.content, opened.response, stream=False)
        finally:
            await opened.aclose()

    async def open_stream(self, request: ChatRequest) -> ChatStream:
        return _XAIStream(await self._send(request, stream=True))
