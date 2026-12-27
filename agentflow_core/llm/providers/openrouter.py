"""OpenRouter's native Chat Completions transport and exact usage receipts."""

from __future__ import annotations

import base64
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass
import json
import math
import struct
from typing import Any

import httpx
from httpx_sse import EventSource, SSEError

from agentflow_core.llm.billing.provider_receipts import (
    ProviderBillingEvidence,
    openrouter_embedding_receipt_from_response,
    openrouter_receipt_from_json,
)
from agentflow_core.llm.http_client import get_shared_http_client
from agentflow_core.llm.providers.chat import (
    ChatOutput,
    ChatRequest,
    ChatStream,
    NativeChatTransport,
    project_chat_output,
)
from agentflow_core.llm.providers.errors import (
    ProviderAcceptedStreamError,
    ProviderRequestNotSent,
    ProviderStreamGenerationError,
    ProviderStreamInterruptedError,
    ProviderStreamPayloadError,
    ProviderStreamTruncatedError,
    ProviderTransportError,
)
from agentflow_core.llm.providers.http import ProviderHTTPResponse, open_provider_response, provider_auth_headers
from agentflow_core.llm.providers.reasoning import OpenRouterReasoningDetails

# Only generation parameters belong in the JSON body. The request can also
# contain transport configuration, including the resolved credential.
_GENERATION_PARAMS = {
    "messages",
    "temperature",
    "tools",
    "tool_choice",
    "response_format",
    "reasoning",
    "max_tokens",
    "max_completion_tokens",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
    "stop",
    "seed",
    "user",
    "session_id",
    "prompt_cache_key",
    "verbosity",
    "service_tier",
    "stream_options",
}


def _decode(raw: str | bytes, response: httpx.Response, *, stream: bool) -> ChatOutput:
    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        raise ProviderTransportError("OpenRouter returned invalid chat JSON") from None
    generation_error = ProviderStreamGenerationError if stream else ProviderTransportError
    if not isinstance(body, dict):
        raise ProviderTransportError("OpenRouter returned a malformed chat response")
    if body.get("error") is not None:
        raise generation_error("OpenRouter reported a generation failure")
    choices = body.get("choices")
    if not isinstance(choices, list) or (not choices and not (stream and isinstance(body.get("usage"), dict))):
        raise ProviderTransportError("OpenRouter returned a malformed chat response")
    for choice in choices:
        if not isinstance(choice, dict):
            raise ProviderTransportError("OpenRouter returned a malformed choice")
        if choice.get("error") is not None or choice.get("finish_reason") == "error":
            raise generation_error("OpenRouter reported a generation failure")
        item = choice.get("delta" if stream else "message")
        if not isinstance(item, dict):
            raise ProviderTransportError("OpenRouter omitted the chat message")
        if "reasoning" in item:
            item["reasoning_content"] = item["reasoning"]
        if "reasoning_details" in item:
            details = OpenRouterReasoningDetails()
            details.append(item["reasoning_details"])
            # Completed blocks are already assembled. Only the stream reader merges fragments.
            item["thinking_blocks"] = deepcopy(item["reasoning_details"])
    output = project_chat_output(body)
    output.billing_evidence = ProviderBillingEvidence(
        receipt=openrouter_receipt_from_json(
            raw, source="chat_stream.usage.cost" if stream else "chat_response.usage.cost"
        ),
        response_headers={
            key: response.headers[key]
            for key in ("x-generation-id", "x-request-id", "request-id")
            if key in response.headers
        },
    )
    return output


async def _post(url: str, *, credentials: dict, body: dict, timeout: Any) -> bytes:  # noqa: ASYNC109  # ASYNC-1[transport-timeout]: httpx request timeout
    client = get_shared_http_client()
    if not isinstance(client, httpx.AsyncClient):
        raise ProviderRequestNotSent("OpenRouter requires the shared HTTP client")
    opened = await open_provider_response(
        client,
        lambda http: http.build_request(
            "POST",
            url,
            headers=provider_auth_headers(
                credentials.get("extra_headers", {}), name="Authorization", value=f"Bearer {credentials['api_key']}"
            ),
            json=body,
            timeout=timeout,
        ),
        provider="OpenRouter",
        stream=False,
    )
    try:
        return opened.response.content
    finally:
        await opened.aclose()


async def request_decision(*, model: str, state: str, questions: dict, credentials: dict) -> bytes:
    """Send one native decision request and retain the original bytes for exact settlement."""
    base = credentials.get("base_url", "https://openrouter.ai/api").rstrip("/").removesuffix("/v1")
    return await _post(
        f"{base}/alpha/decisions",
        credentials=credentials,
        body={"model": model.removeprefix("openrouter/"), "state": state, "questions": questions},
        timeout=60,
    )


@dataclass
class OpenRouterEmbeddings:
    id: str | None
    model: str | None
    usage: dict | None
    billing_evidence: ProviderBillingEvidence
    rows: Any
    input_count: int

    @property
    def data(self) -> list[dict]:
        # Embedding consumers read vectors after settlement. A paid malformed vector still carries an exact charge.
        if not isinstance(self.rows, list) or len(self.rows) != self.input_count:
            raise ProviderTransportError("OpenRouter returned the wrong number of embeddings")
        vectors = {}
        for row in self.rows:
            index = row.get("index") if isinstance(row, dict) else None
            if type(index) is not int or not 0 <= index < self.input_count or index in vectors:
                raise ProviderTransportError("OpenRouter returned an invalid embedding index")
            vector = row.get("embedding")
            if isinstance(vector, str):
                try:
                    vector = [v for (v,) in struct.iter_unpack("<f", base64.b64decode(vector, validate=True))]
                except (ValueError, struct.error):
                    raise ProviderTransportError("OpenRouter returned an invalid base64 embedding") from None
            if (
                not isinstance(vector, list)
                or not vector
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in vector)
            ):
                raise ProviderTransportError("OpenRouter returned an invalid embedding vector")
            vectors[index] = {"index": index, "embedding": vector}
        return [vectors[index] for index in range(self.input_count)]


async def request_embeddings(parameters: dict) -> OpenRouterEmbeddings:
    supported = {"model", "input", "input_type", "encoding_format", "dimensions", "user", "provider"}
    if (
        unknown := parameters.keys()
        - supported
        - {"api_key", "base_url", "extra_headers", "timeout", "max_retries", "num_retries"}
    ):
        raise ProviderRequestNotSent(f"Unsupported OpenRouter embedding parameters: {', '.join(sorted(unknown))}")
    body = {name: parameters[name] for name in supported if name in parameters}
    body["model"] = body["model"].removeprefix("openrouter/")
    base = parameters.get("base_url", "https://openrouter.ai/api/v1").rstrip("/")
    raw = await _post(
        f"{base}/embeddings",
        credentials=parameters,
        body=body,
        timeout=parameters.get("timeout", httpx.USE_CLIENT_DEFAULT),
    )
    receipt = openrouter_embedding_receipt_from_response(raw)
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ProviderTransportError("OpenRouter returned a malformed embedding response")
    return OpenRouterEmbeddings(
        payload.get("id"),
        payload.get("model"),
        payload.get("usage"),
        ProviderBillingEvidence(receipt=receipt),
        payload.get("data"),
        len(body["input"]),
    )


class _OpenRouterStream:
    def __init__(self, opened: ProviderHTTPResponse):
        self._opened = opened
        self._response = opened.response
        self._events = self._read()

    def __aiter__(self) -> AsyncIterator[ChatOutput]:
        return self._events

    async def _read(self) -> AsyncGenerator[ChatOutput, None]:
        try:
            async with aclosing(EventSource(self._response).aiter_sse()) as events:
                async for event in events:
                    if event.data == "[DONE]":
                        return
                    if event.data:
                        yield _decode(event.data, self._response, stream=True)
            raise ProviderStreamTruncatedError("OpenRouter stream ended before the completion marker")
        except ProviderAcceptedStreamError:
            raise
        except ProviderTransportError as exc:
            raise ProviderStreamPayloadError("OpenRouter returned an invalid stream event") from exc
        except (httpx.RequestError, SSEError):
            raise ProviderStreamInterruptedError("OpenRouter stream was interrupted") from None
        finally:
            await self._opened.aclose()

    async def aclose(self) -> None:
        try:
            await self._events.aclose()
        finally:
            await self._opened.aclose()


class OpenRouterChatAdapter(NativeChatTransport):
    async def _send(self, request: ChatRequest, *, stream: bool) -> ProviderHTTPResponse:
        client = request.client
        if not isinstance(client, httpx.AsyncClient):
            raise ProviderRequestNotSent("OpenRouter requires the shared HTTP client")
        params = request.parameters
        api_key = params.get("api_key")
        if not api_key:
            raise ProviderRequestNotSent("OpenRouter requires a resolved API key")
        request.require_supported_parameters(
            "OpenRouter",
            _GENERATION_PARAMS | {"model", "stream", "timeout", "extra_headers", "extra_body", "api_key", "base_url"},
        )
        body = {key: params[key] for key in _GENERATION_PARAMS if key in params and params[key] is not None}
        if "messages" in body:
            messages = []
            for original in body["messages"]:
                message = dict(original)
                blocks = message.pop("thinking_blocks", None)
                if blocks is not None:
                    if "reasoning_details" in message:
                        raise ProviderRequestNotSent("OpenRouter reasoning replay has conflicting representations")
                    try:
                        OpenRouterReasoningDetails().append(blocks)
                    except ProviderTransportError as exc:
                        raise ProviderRequestNotSent("Invalid OpenRouter reasoning replay blocks") from exc
                    message["reasoning_details"] = blocks
                messages.append(message)
            body["messages"] = messages
        if not stream:
            body.pop("stream_options", None)
        extra = params.get("extra_body", {})
        if duplicated := extra.keys() & (_GENERATION_PARAMS | {"model", "stream", "usage"}):
            raise ProviderRequestNotSent(f"OpenRouter extra_body conflicts with {', '.join(sorted(duplicated))}")
        body.update(extra)
        body.update(model=request.model.removeprefix("openrouter/"), stream=stream, usage={"include": True})
        headers = provider_auth_headers(
            params.get("extra_headers", {}), name="Authorization", value=f"Bearer {api_key}"
        )
        if stream:
            headers["Accept"] = "text/event-stream"
        url = params.get("base_url", "https://openrouter.ai/api/v1").rstrip("/") + "/chat/completions"
        options = {"timeout": params["timeout"]} if "timeout" in params else {}
        return await open_provider_response(
            client,
            lambda transport: transport.build_request("POST", url, json=body, headers=headers, **options),
            provider="OpenRouter",
            before_send=request.before_send,
            stream=stream,
        )

    async def complete(self, request: ChatRequest) -> ChatOutput:
        opened = await self._send(request, stream=False)
        try:
            return _decode(opened.response.content, opened.response, stream=False)
        finally:
            await opened.aclose()

    async def open_stream(self, request: ChatRequest) -> ChatStream:
        return _OpenRouterStream(await self._send(request, stream=True))
