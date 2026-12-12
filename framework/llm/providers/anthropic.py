"""Native Anthropic Messages transport and signed-thinking stream projection."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from copy import deepcopy
import json
from typing import Any

import httpx
from httpx_sse import EventSource

from config import environment as envvars
from framework.billing.provider_receipts import ProviderBillingEvidence
from framework.llm.model_registry import get_model_spec
from framework.llm.providers.chat import (
    ChatChoice,
    ChatMessage,
    ChatOutput,
    ChatRequest,
    FunctionCall,
    NativeChatTransport,
    ToolCall,
)
from framework.llm.providers.errors import (
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderRequestNotSent,
    ProviderTransportError,
    ProviderUnavailableError,
)
from framework.llm.providers.http import ProviderHTTPResponse, open_provider_response, provider_auth_headers
from framework.llm.reasoning import REASONING_BUDGET_TOKENS
from framework.llm.thinking_history import CONTEXT_MANAGEMENT_BETA, thinking_history_context
from framework.llm.usage_helpers import extract_cache_tokens
from framework.utils.http_client import create_http_client


def _blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if content is None:
        return []
    if not isinstance(content, list):
        raise ProviderRequestError("Anthropic message content must be text or a block list")
    blocks = []
    for block in content:
        if block.get("type") == "image_url":
            image = block["image_url"]
            url = image["url"] if isinstance(image, dict) else image
            if url.startswith("data:"):
                media, data = url.split(",", 1)
                if not media.endswith(";base64"):
                    raise ProviderRequestError("Anthropic inline images require base64 encoding")
                source = {"type": "base64", "media_type": media[5:-7], "data": data}
            else:
                source = {"type": "url", "url": url}
            blocks.append({"type": "image", "source": source})
        elif block.get("type") in {"text", "image", "document"}:
            blocks.append(dict(block))
        else:
            raise ProviderRequestError(f"Unsupported Anthropic input block: {block.get('type')}")
    return blocks


def _anthropic_messages(raw_messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Map chat messages to Anthropic system blocks and alternating-role messages."""
    system: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []
    for message in raw_messages:
        role = message["role"]
        if role in {"system", "developer"}:
            system.extend(_blocks(message.get("content")))
            continue
        if role == "tool":
            role = "user"
            content = [
                {
                    "type": "tool_result",
                    "tool_use_id": message["tool_call_id"],
                    "content": _blocks(message.get("content")),
                }
            ]
        elif role in {"assistant", "user"}:
            content = [dict(block) for block in message.get("thinking_blocks", [])]
            content.extend(_blocks(message.get("content")))
            for call in message.get("tool_calls") or []:
                arguments = json.loads(call["function"]["arguments"])
                if not isinstance(arguments, dict):
                    raise ProviderRequestError("Anthropic tool arguments must be a JSON object")
                content.append(
                    {"type": "tool_use", "id": call["id"], "name": call["function"]["name"], "input": arguments}
                )
        else:
            raise ProviderRequestError(f"Unsupported Anthropic message role: {role}")
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(content)
        else:
            messages.append({"role": role, "content": content})
    return system, messages


def _apply_anthropic_tools(params: Mapping[str, Any], body: dict[str, Any]) -> None:
    body["tools"] = []
    for tool in params["tools"]:
        function = tool["function"]
        native = {key: value for key, value in function.items() if key != "parameters"}
        native["input_schema"] = function.get(
            "parameters", {"type": "object", "properties": {}, "additionalProperties": False}
        )
        if "cache_control" in tool:
            native["cache_control"] = tool["cache_control"]
        body["tools"].append(native)
    choice = params.get("tool_choice", "auto")
    if isinstance(choice, str):
        body["tool_choice"] = {"type": "any" if choice == "required" else choice}
    else:
        body["tool_choice"] = {"type": "tool", "name": choice["function"]["name"]}


def _apply_anthropic_reasoning_effort(model: str, effort: str, body: dict[str, Any]) -> None:
    spec = get_model_spec(model)
    if effort == "none":
        body["thinking"] = {"type": "disabled"}
    elif spec is not None and spec.thinking_mechanism == "adaptive":
        body["thinking"] = {"type": "adaptive"}
        body.setdefault("output_config", {})["effort"] = effort
    else:
        body["thinking"] = {"type": "enabled", "budget_tokens": REASONING_BUDGET_TOKENS[effort]}


def anthropic_request_body(request: ChatRequest, *, stream: bool | None) -> dict[str, Any]:
    params = request.parameters
    allowed = {
        "model",
        "messages",
        "stream",
        "max_tokens",
        "temperature",
        "top_p",
        "top_k",
        "thinking",
        "output_config",
        "service_tier",
        "metadata",
        "stop",
        "tools",
        "tool_choice",
        "reasoning_effort",
        "response_format",
        "extra_body",
        "api_key",
        "api_base",
        "extra_headers",
        "thinking_history",
        "timeout",
        "stream_options",
        "allowed_openai_params",
    }
    request.require_supported_parameters("Anthropic", allowed)
    if type(params.get("max_tokens")) is not int or params["max_tokens"] < 0:
        raise ProviderRequestError("Anthropic max_tokens must be a nonnegative integer")
    body: dict[str, Any] = {"model": request.model.removeprefix("anthropic/")}
    if stream is not None:
        body["stream"] = stream
    system, messages = _anthropic_messages(params["messages"])
    body["messages"] = messages
    if system:
        body["system"] = system
    for key in ("max_tokens", "temperature", "top_p", "top_k", "thinking", "output_config", "service_tier", "metadata"):
        if params.get(key) is not None:
            body[key] = deepcopy(params[key])
    if params.get("stop") is not None:
        body["stop_sequences"] = [params["stop"]] if isinstance(params["stop"], str) else params["stop"]
    if params.get("tools"):
        _apply_anthropic_tools(params, body)
    effort = params.get("reasoning_effort")
    if effort is not None and "thinking" not in body:
        _apply_anthropic_reasoning_effort(request.model, effort, body)
    response_format = params.get("response_format")
    if response_format and response_format["type"] == "json_schema":
        body.setdefault("output_config", {})["format"] = {
            "type": "json_schema",
            "schema": response_format["json_schema"]["schema"],
        }
    if params.get("thinking_history") is not None:
        body["context_management"] = thinking_history_context(params["thinking_history"], request.model)
    extra = params.get("extra_body")
    if extra:
        for key, value in extra.items():
            if key in body and body[key] != value:
                raise ProviderRequestError(f"Anthropic extra_body conflicts with {key}")
            body[key] = value
    return body


def _usage(raw: dict[str, Any]) -> dict[str, Any]:
    if "input_tokens" not in raw or "output_tokens" not in raw:
        raise ProviderTransportError("Anthropic usage must report input_tokens and output_tokens")
    values = {}
    for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        value = raw.get(key, 0)
        if type(value) is not int or value < 0:
            raise ProviderTransportError(f"Anthropic {key} must be a non-negative integer")
        values[key] = value
    try:
        cache = extract_cache_tokens(raw)
    except ValueError as exc:
        raise ProviderTransportError("Anthropic returned inconsistent cache usage") from exc
    prompt = values["input_tokens"] + cache.cache_creation_tokens + cache.cache_read_tokens
    return {
        **raw,
        "prompt_tokens": prompt,
        "completion_tokens": values["output_tokens"],
        "total_tokens": prompt + values["output_tokens"],
    }


def _finish(reason: str | None) -> str | None:
    if reason is None:
        return None
    if reason in {"end_turn", "stop_sequence", "refusal"}:
        return "stop"
    if reason in {"max_tokens", "model_context_window_exceeded"}:
        return "length"
    if reason == "tool_use":
        return "tool_calls"
    raise ProviderTransportError(f"Unsupported Anthropic stop reason: {reason}")


def _complete(payload: dict[str, Any], headers: httpx.Headers) -> ChatOutput:
    text: list[str] = []
    thinking: list[dict[str, Any]] = []
    calls: list[ToolCall] = []
    for block in payload["content"]:
        if block["type"] == "text":
            text.append(block["text"])
        elif block["type"] in {"thinking", "redacted_thinking"}:
            thinking.append(block)
        elif block["type"] == "tool_use":
            calls.append(
                ToolCall(
                    id=block["id"],
                    type="function",
                    function=FunctionCall(block["name"], json.dumps(block["input"], ensure_ascii=False)),
                )
            )
        else:
            raise ProviderTransportError(f"Unsupported Anthropic output block: {block['type']}")
    return ChatOutput(
        id=payload["id"],
        model=payload["model"],
        object="chat.completion",
        usage=_usage(payload["usage"]),
        service_tier=payload["usage"].get("service_tier"),
        choices=[
            ChatChoice(
                message=ChatMessage(
                    role="assistant",
                    content="".join(text),
                    tool_calls=calls or None,
                    thinking_blocks=thinking or None,
                    reasoning_content="".join(block.get("thinking", "") for block in thinking) or None,
                ),
                finish_reason=_finish(payload["stop_reason"]),
            )
        ],
        billing_evidence=ProviderBillingEvidence(response_headers=dict(headers), original_usage=payload["usage"]),
    )


class _AnthropicStream:
    def __init__(self, opened: ProviderHTTPResponse):
        self._opened = opened
        self._response = opened.response
        self._iterator = self._events()

    def __aiter__(self) -> AsyncIterator[ChatOutput]:
        return self

    async def __anext__(self) -> ChatOutput:
        try:
            return await anext(self._iterator)
        except StopAsyncIteration:
            await self.aclose()
            raise
        except httpx.RequestError as exc:
            await self.aclose()
            raise ProviderConnectionError("Anthropic stream connection failed") from exc
        except BaseException:
            await self.aclose()
            raise

    async def _events(self) -> AsyncGenerator[ChatOutput, None]:
        identity: dict[str, Any] = {}
        usage: dict[str, Any] = {}
        blocks: dict[int, dict[str, Any]] = {}
        argument_indices: set[int] = set()
        async for sse in EventSource(self._response).aiter_sse():
            if not sse.data:
                continue
            event = json.loads(sse.data)
            kind = event["type"]
            message = ChatMessage()
            finish = None
            if kind == "error":
                error_kind = event["error"]["type"]
                error_type = {
                    "overloaded_error": ProviderUnavailableError,
                    "api_error": ProviderUnavailableError,
                    "rate_limit_error": ProviderRateLimitError,
                    "authentication_error": ProviderAuthenticationError,
                    "permission_error": ProviderAuthenticationError,
                    "invalid_request_error": ProviderRequestError,
                }.get(error_kind, ProviderTransportError)
                raise error_type(f"Anthropic stream reported {error_kind}")
            if kind == "message_start":
                identity = event["message"]
                usage.update(identity["usage"])
            elif kind == "content_block_start":
                index = event["index"]
                block = event["content_block"]
                blocks[index] = block
                if block["type"] == "tool_use":
                    message.tool_calls = [
                        ToolCall(id=block["id"], index=index, type="function", function=FunctionCall(block["name"], ""))
                    ]
                elif block["type"] == "text":
                    message.content = block["text"] or None
                elif block["type"] in {"thinking", "redacted_thinking"}:
                    message.thinking_blocks = [block]
                    message.reasoning_content = block.get("thinking") or None
                else:
                    raise ProviderTransportError(f"Unsupported Anthropic stream block: {block['type']}")
            elif kind == "content_block_delta":
                delta = event["delta"]
                if delta["type"] == "text_delta":
                    message.content = delta["text"]
                elif delta["type"] == "thinking_delta":
                    message.reasoning_content = delta["thinking"]
                    message.thinking_blocks = [{"type": "thinking", "thinking": delta["thinking"]}]
                elif delta["type"] == "signature_delta":
                    message.thinking_blocks = [{"type": "thinking", "thinking": "", "signature": delta["signature"]}]
                elif delta["type"] == "input_json_delta":
                    if not delta["partial_json"]:
                        # An argument-less call streams one empty fragment; its start block's input is the arguments.
                        continue
                    argument_indices.add(event["index"])
                    message.tool_calls = [
                        ToolCall(index=event["index"], function=FunctionCall(arguments=delta["partial_json"]))
                    ]
                else:
                    raise ProviderTransportError(f"Unsupported Anthropic stream delta: {delta['type']}")
            elif kind == "content_block_stop":
                index = event["index"]
                if blocks[index]["type"] == "tool_use" and index not in argument_indices:
                    message.tool_calls = [
                        ToolCall(index=index, function=FunctionCall(arguments=json.dumps(blocks[index]["input"])))
                    ]
            elif kind == "message_delta":
                usage.update(event.get("usage", {}))
                finish = _finish(event["delta"].get("stop_reason"))
            elif kind == "message_stop":
                pass
            elif kind != "ping":
                raise ProviderTransportError(f"Unsupported Anthropic stream event: {kind}")
            yield ChatOutput(
                id=identity.get("id"),
                model=identity.get("model"),
                object="chat.completion.chunk",
                choices=[ChatChoice(delta=message, finish_reason=finish)],
                usage=_usage(usage) if kind in {"message_start", "message_delta", "message_stop"} else None,
                service_tier=usage.get("service_tier"),
                billing_evidence=ProviderBillingEvidence(
                    response_headers=dict(self._response.headers), original_usage=dict(usage)
                ),
            )
            if kind == "message_stop":
                return
        raise ProviderTransportError("Anthropic stream ended before message_stop")

    async def aclose(self) -> None:
        try:
            await self._iterator.aclose()
        finally:
            await self._opened.aclose()


class AnthropicChatAdapter(NativeChatTransport):
    async def _open(
        self, request: ChatRequest, *, stream: bool, body: dict[str, Any] | None = None, count_tokens: bool = False
    ) -> ProviderHTTPResponse:
        params = request.parameters
        if request.client is not None and not isinstance(request.client, httpx.AsyncClient):
            raise ProviderRequestNotSent("Anthropic transport requires an httpx.AsyncClient")
        if not isinstance(params.get("api_key"), str) or not params["api_key"]:
            raise ProviderRequestNotSent("Anthropic requires a resolved API key")
        headers = httpx.Headers(
            {
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
                **provider_auth_headers(params.get("extra_headers", {}), name="x-api-key", value=params["api_key"]),
            }
        )
        if params.get("thinking_history") is not None:
            betas = headers.get("anthropic-beta", "").split(",")
            headers["anthropic-beta"] = ",".join(
                dict.fromkeys([beta for beta in betas if beta] + [CONTEXT_MANAGEMENT_BETA])
            )
        base_url = (params.get("api_base") or envvars.ANTHROPIC_API_BASE.get() or "https://api.anthropic.com").rstrip(
            "/"
        )
        if base_url.endswith("/v1/messages"):
            url = base_url
        elif base_url.endswith("/v1"):
            url = f"{base_url}/messages"
        else:
            url = f"{base_url}/v1/messages"
        if count_tokens:
            url = f"{url}/count_tokens"
        client = request.client if request.client is not None else create_http_client()
        owns_client = client is not request.client
        return await open_provider_response(
            client,
            lambda transport: transport.build_request(
                "POST",
                url,
                headers=headers,
                json=body if body is not None else anthropic_request_body(request, stream=stream),
                timeout=params.get("timeout", 60),
            ),
            before_send=request.before_send,
            provider="Anthropic",
            stream=stream,
            owns_client=owns_client,
        )

    async def complete(self, request: ChatRequest) -> ChatOutput:
        opened = await self._open(request, stream=False)
        try:
            return _complete(opened.response.json(), opened.response.headers)
        finally:
            await opened.aclose()

    async def open_stream(self, request: ChatRequest) -> _AnthropicStream:
        return _AnthropicStream(await self._open(request, stream=True))

    async def count_input_tokens(self, request: ChatRequest) -> int:
        # Count the same encoded system, messages and tool schemas. Generation-only
        # controls are absent from Anthropic's free count endpoint.
        body = anthropic_request_body(request, stream=None)
        for key in ("max_tokens", "temperature", "top_p", "top_k", "service_tier", "metadata", "stop_sequences"):
            body.pop(key, None)
        allowed = {
            "model",
            "messages",
            "system",
            "tools",
            "tool_choice",
            "thinking",
            "output_config",
            "cache_control",
            "speed",
            "context_management",
        }
        if body.keys() - allowed:
            raise ProviderRequestNotSent("Unsupported Anthropic token-count request fields")

        def validate_sources(blocks: list[dict[str, Any]]) -> None:
            for block in blocks:
                if block.get("type") in {"image", "document"} and block.get("source", {}).get("type") != "base64":
                    raise ProviderRequestNotSent("Anthropic token counting requires base64 image and document sources")
                if block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                    validate_sources(block["content"])

        for message in body["messages"]:
            validate_sources(message["content"])
        validate_sources(body.get("system", []))
        opened = await self._open(request, stream=False, body=body, count_tokens=True)
        try:
            result = opened.response.json()
            tokens = result.get("input_tokens") if isinstance(result, dict) else None
            if type(tokens) is not int or tokens < 0:
                raise ProviderTransportError("Anthropic token count must report nonnegative input_tokens")
            return tokens
        finally:
            await opened.aclose()
