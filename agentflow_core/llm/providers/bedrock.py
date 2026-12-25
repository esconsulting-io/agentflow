"""Native async Bedrock Converse transport using botocore signing and event framing.

Wire contract: https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html
The service owns retries/admission/accounting; this adapter sends exactly one HTTP request.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from copy import deepcopy
from functools import lru_cache
import json
import re
from typing import Any
from urllib.parse import quote

from botocore import UNSIGNED
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials
from botocore.eventstream import ChecksumMismatch, EventStreamBuffer, InvalidHeadersLength, InvalidPayloadLength
import httpx

from agentflow_core.llm.billing.provider_receipts import ProviderBillingEvidence
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.providers.bedrock_identity import create_aws_client
from agentflow_core.llm.providers.chat import (
    ChatChoice,
    ChatMessage,
    ChatOutput,
    ChatRequest,
    FunctionCall,
    NativeChatTransport,
    ToolCall,
)
from agentflow_core.llm.providers.errors import (
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderRequestNotSent,
    ProviderTransportError,
    ProviderUnavailableError,
)
from agentflow_core.llm.providers.http import ProviderHTTPResponse, open_provider_response
from agentflow_core.llm.reasoning import REASONING_BUDGET_TOKENS
from agentflow_core.utils.http_client import create_http_client

_STOP_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "guardrail_intervened": "content_filter",
    "content_filtered": "content_filter",
    "model_context_window_exceeded": "length",
}
_REGION = re.compile(r"[a-z]{2}(?:-gov)?-[a-z0-9-]+-\d+")
_NATIVE_BLOCKS = {
    "text",
    "image",
    "document",
    "video",
    "toolUse",
    "toolResult",
    "reasoningContent",
    "guardContent",
    "cachePoint",
}


def _cache_point(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or value.get("type") != "ephemeral":
        raise ProviderRequestError("Bedrock cache_control requires an ephemeral cache marker")
    point: dict[str, str] = {"type": "default"}
    if "ttl" in value:
        if value["ttl"] not in {"5m", "1h"}:
            raise ProviderRequestError("Bedrock cache TTL must be 5m or 1h")
        point["ttl"] = value["ttl"]
    return {"cachePoint": point}


def _parts(content: Any) -> list[dict[str, Any]]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if not isinstance(content, list):
        raise ProviderRequestError("Bedrock message content must be text or content blocks")
    result: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            raise ProviderRequestError("Bedrock content blocks must be objects")
        kind = part.get("type")
        if kind == "text":
            result.append({"text": part["text"]})
        elif kind in {"image_url", "input_image"}:
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if not isinstance(url, str) or not url.startswith("data:image/") or ";base64," not in url:
                raise ProviderRequestError("Bedrock images require resolved base64 image content")
            media, data = url.split(";base64,", 1)
            image_format = media.removeprefix("data:image/")
            result.append(
                {"image": {"format": "jpeg" if image_format == "jpg" else image_format, "source": {"bytes": data}}}
            )
        elif kind == "image" and isinstance(part.get("source"), dict):
            source = part["source"]
            if source.get("type") != "base64":
                raise ProviderRequestError("Bedrock images require resolved base64 image content")
            result.append(
                {"image": {"format": source["media_type"].removeprefix("image/"), "source": {"bytes": source["data"]}}}
            )
        elif kind == "thinking":
            result.append(
                {
                    "reasoningContent": {
                        "reasoningText": {
                            "text": part["thinking"],
                            **({"signature": part["signature"]} if "signature" in part else {}),
                        }
                    }
                }
            )
        elif kind == "redacted_thinking":
            result.append({"reasoningContent": {"redactedContent": part["data"]}})
        elif kind is None and len(part) == 1 and set(part) <= _NATIVE_BLOCKS:
            result.append(deepcopy(part))
        else:
            raise ProviderRequestError(f"Unsupported Bedrock content block type: {kind!r}")
        if "cache_control" in part:
            result.append(_cache_point(part["cache_control"]))
    return result


def _converse_messages(raw_messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Map chat messages to Converse system blocks and alternating-role messages."""
    system: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []
    for message in raw_messages:
        role = message["role"]
        blocks = _parts(message.get("content"))
        if role in {"system", "developer"}:
            if any(not (set(block) <= {"text", "cachePoint"}) for block in blocks):
                raise ProviderRequestError("Bedrock system instructions must contain text and cache markers")
            system.extend(blocks)
            if "cache_control" in message:
                system.append(_cache_point(message["cache_control"]))
            continue
        if role == "tool":
            markers = [block for block in blocks if "cachePoint" in block]
            result_content = [block for block in blocks if "cachePoint" not in block]
            blocks = [{"toolResult": {"toolUseId": message["tool_call_id"], "content": result_content}}, *markers]
            role = "user"
        elif role == "assistant":
            signed = _parts(message.get("thinking_blocks"))
            blocks = signed + blocks
            for call in message.get("tool_calls", []):
                function = call["function"]
                arguments = json.loads(function["arguments"])
                if not isinstance(arguments, dict):
                    raise ProviderRequestError("Bedrock tool arguments must be a JSON object")
                blocks.append({"toolUse": {"toolUseId": call["id"], "name": function["name"], "input": arguments}})
        elif role != "user":
            raise ProviderRequestError(f"Unsupported Bedrock message role: {role!r}")
        if "cache_control" in message:
            blocks.append(_cache_point(message["cache_control"]))
        if not blocks:
            raise ProviderRequestError("Bedrock conversation messages cannot be empty")
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})
    return system, messages


def _converse_tool_config(parameters: Mapping[str, Any]) -> dict[str, Any] | None:
    tools = []
    for tool in parameters.get("tools", []):
        function = tool["function"]
        spec = {
            "name": function["name"],
            "inputSchema": {
                "json": function.get("parameters", {"type": "object", "properties": {}, "additionalProperties": False})
            },
        }
        for key in ("description", "strict"):
            if key in function:
                spec[key] = function[key]
        tools.append({"toolSpec": spec})
        if "cache_control" in tool:
            tools.append(_cache_point(tool["cache_control"]))
    choice = parameters.get("tool_choice", "auto")
    if tools and choice != "none":
        tool_choice = (
            {"auto": {}}
            if choice == "auto"
            else {"any": {}}
            if choice == "required"
            else {"tool": {"name": choice["function"]["name"]}}
        )
        return {"tools": tools, "toolChoice": tool_choice}
    return None


def _apply_converse_model_fields(request: ChatRequest, parameters: Mapping[str, Any], payload: dict[str, Any]) -> None:
    """Set native model request fields, including the thinking configuration for ``reasoning_effort``."""
    additional = deepcopy(parameters.get("additionalModelRequestFields", {}))
    for key in ("thinking", "output_config", "top_k"):
        if parameters.get(key) is not None:
            additional[key] = parameters[key]
    effort = parameters.get("reasoning_effort")
    if effort == "none":
        additional.pop("thinking", None)
    elif effort is not None:
        if effort not in REASONING_BUDGET_TOKENS:
            raise ProviderRequestError("Unsupported Bedrock reasoning effort")
        spec = get_model_spec(request.model)
        if spec is None or spec.thinking_mechanism not in {"budget", "adaptive"}:
            raise ProviderRequestError("Bedrock reasoning requires registered native thinking capabilities")
        if spec.thinking_mechanism == "adaptive":
            additional["thinking"] = {"type": "adaptive"}
            payload["outputConfig"] = {"effort": effort}
        else:
            additional["thinking"] = {"type": "enabled", "budget_tokens": REASONING_BUDGET_TOKENS[effort]}
    if additional:
        payload["additionalModelRequestFields"] = additional


def _apply_converse_response_format(payload: dict[str, Any], response_format: dict[str, Any]) -> None:
    if response_format["type"] == "json_schema":
        schema = response_format["json_schema"]
        payload.setdefault("outputConfig", {})["textFormat"] = {
            "type": "json_schema",
            "structure": {
                "jsonSchema": {
                    "name": schema["name"],
                    "schema": json.dumps(schema["schema"]),
                    **({"description": schema["description"]} if "description" in schema else {}),
                }
            },
        }
    elif response_format["type"] == "json_object":
        payload.setdefault("system", []).append({"text": "Return exactly one JSON object."})
    else:
        raise ProviderRequestError("Unsupported Bedrock response format")


def _converse_payload(request: ChatRequest) -> dict[str, Any]:
    request.require_supported_parameters(
        "Bedrock",
        {
            "model",
            "messages",
            "stream",
            "stream_options",
            "timeout",
            "max_tokens",
            "temperature",
            "top_p",
            "stop",
            "tools",
            "tool_choice",
            "additionalModelRequestFields",
            "thinking",
            "output_config",
            "top_k",
            "reasoning_effort",
            "response_format",
            "service_tier",
            "guardrailConfig",
            "performanceConfig",
            "additionalModelResponseFieldPaths",
            "requestMetadata",
            "projectIdentifier",
            "api_key",
            "aws_region_name",
            "aws_access_key_id",
            "aws_secret_access_key",
            "aws_session_token",
        },
    )
    parameters = request.parameters
    system, messages = _converse_messages(parameters["messages"])
    payload: dict[str, Any] = {"messages": messages}
    if system:
        payload["system"] = system
    inference = {
        native: parameters[key]
        for key, native in (
            ("max_tokens", "maxTokens"),
            ("temperature", "temperature"),
            ("top_p", "topP"),
            ("stop", "stopSequences"),
        )
        if parameters.get(key) is not None
    }
    if isinstance(inference.get("stopSequences"), str):
        inference["stopSequences"] = [inference["stopSequences"]]
    if inference:
        payload["inferenceConfig"] = inference
    tool_config = _converse_tool_config(parameters)
    if tool_config is not None:
        payload["toolConfig"] = tool_config
    _apply_converse_model_fields(request, parameters, payload)
    response_format = parameters.get("response_format")
    if response_format is not None:
        _apply_converse_response_format(payload, response_format)
    if parameters.get("service_tier") is not None:
        payload["serviceTier"] = {"type": parameters["service_tier"]}
    for key in (
        "guardrailConfig",
        "performanceConfig",
        "additionalModelResponseFieldPaths",
        "requestMetadata",
        "projectIdentifier",
    ):
        if key in parameters:
            payload[key] = parameters[key]
    return payload


def _usage(raw: Mapping[str, Any]) -> dict[str, Any]:
    for key in ("inputTokens", "outputTokens", "totalTokens", "cacheReadInputTokens", "cacheWriteInputTokens"):
        if key in raw and (type(raw[key]) is not int or raw[key] < 0):
            raise ProviderTransportError(f"Bedrock usage {key} must be a non-negative integer")
    for key in ("inputTokens", "outputTokens", "totalTokens"):
        if key not in raw:
            raise ProviderTransportError(f"Bedrock response omitted usage {key}")
    details = raw.get("cacheDetails")
    if details is not None:
        if not isinstance(details, list):
            raise ProviderTransportError("Bedrock cacheDetails must be a list")
        ttls = set()
        for item in details:
            if (
                not isinstance(item, dict)
                or item.get("ttl") not in {"5m", "1h"}
                or item["ttl"] in ttls
                or type(item.get("inputTokens")) is not int
                or item["inputTokens"] < 0
            ):
                raise ProviderTransportError("Bedrock cacheDetails contains invalid or duplicate TTL evidence")
            ttls.add(item["ttl"])
        if sum(item["inputTokens"] for item in details) != raw.get("cacheWriteInputTokens", 0):
            raise ProviderTransportError("Bedrock cacheDetails do not reconcile to cacheWriteInputTokens")
    prompt = raw["inputTokens"] + raw.get("cacheReadInputTokens", 0) + raw.get("cacheWriteInputTokens", 0)
    return {
        **raw,
        "prompt_tokens": prompt,
        "completion_tokens": raw["outputTokens"],
        "total_tokens": prompt + raw["outputTokens"],
        **({"cache_details": deepcopy(details)} if details is not None else {}),
    }


def _thinking(block: Mapping[str, Any]) -> dict[str, Any]:
    if "redactedContent" in block:
        return {"type": "redacted_thinking", "data": block["redactedContent"]}
    text = block["reasoningText"]
    return {
        "type": "thinking",
        "thinking": text["text"],
        **({"signature": text["signature"]} if "signature" in text else {}),
    }


def _output(raw: dict[str, Any], model: str, headers: Mapping[str, str]) -> ChatOutput:
    content, calls, thinking = [], [], []
    for block in raw["output"]["message"]["content"]:
        if "text" in block:
            content.append(block["text"])
        elif "toolUse" in block:
            tool = block["toolUse"]
            calls.append(
                ToolCall(
                    id=tool["toolUseId"],
                    type="function",
                    function=FunctionCall(
                        name=tool["name"], arguments=json.dumps(tool["input"], separators=(",", ":"))
                    ),
                )
            )
        elif "reasoningContent" in block:
            thinking.append(_thinking(block["reasoningContent"]))
        else:
            raise ProviderTransportError("Bedrock returned an unsupported assistant content block")
    raw_usage = raw["usage"]
    tier = raw.get("serviceTier", {}).get("type")
    return ChatOutput(
        choices=[
            ChatChoice(
                message=ChatMessage(
                    role="assistant",
                    content="".join(content) or None,
                    tool_calls=calls or None,
                    thinking_blocks=thinking or None,
                    reasoning_content="".join(block.get("thinking", "") for block in thinking) or None,
                ),
                finish_reason=_STOP_REASONS.get(raw["stopReason"], raw["stopReason"]),
            )
        ],
        usage=_usage(raw_usage),
        model=model,
        id=headers.get("x-amzn-requestid"),
        service_tier=tier,
        billing_evidence=ProviderBillingEvidence(response_headers=dict(headers), original_usage=deepcopy(raw_usage)),
    )


@lru_cache(maxsize=32)
def _runtime_endpoint(region: str) -> str:
    # Resolve partitions/FIPS through the SDK public client metadata. UNSIGNED prevents credential-chain I/O;
    # the temporary client sends no requests and never owns the actual chat transport.
    client = create_aws_client("bedrock-runtime", region_name=region, config=Config(signature_version=UNSIGNED))
    try:
        return client.meta.endpoint_url
    finally:
        client.close()


def _http_request(request: ChatRequest, client: httpx.AsyncClient, *, stream: bool) -> httpx.Request:
    params = request.parameters
    region = params.get("aws_region_name")
    if not isinstance(region, str) or _REGION.fullmatch(region) is None:
        raise ProviderRequestError("Bedrock source region must be explicit")
    endpoint = _runtime_endpoint(region)
    model = request.model.removeprefix("bedrock/").removeprefix("converse/")
    if not model or request.model == model:
        raise ProviderRequestError("Bedrock requires a provider-qualified model ID")
    url = f"{endpoint}/model/{quote(model, safe='')}/converse{'-stream' if stream else ''}"
    try:
        body = json.dumps(_converse_payload(request), separators=(",", ":")).encode()
    except (KeyError, TypeError, ValueError) as exc:
        raise ProviderRequestError("Bedrock request does not satisfy the Converse contract") from exc
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/vnd.amazon.eventstream" if stream else "application/json",
    }
    bearer = params.get("api_key")
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    else:
        access, secret = params.get("aws_access_key_id"), params.get("aws_secret_access_key")
        if not isinstance(access, str) or not access or not isinstance(secret, str) or not secret:
            raise ProviderAuthenticationError("Bedrock IAM requests require the resolved frozen AWS credentials")
        signing_request = AWSRequest(method="POST", url=url, data=body, headers=headers)
        SigV4Auth(Credentials(access, secret, params.get("aws_session_token")), "bedrock", region).add_auth(
            signing_request
        )
        headers = dict(signing_request.headers)
    return client.build_request("POST", url, content=body, headers=headers, timeout=params.get("timeout", 600))


class _BedrockStream:
    def __init__(self, opened: ProviderHTTPResponse, *, model: str):
        self._opened, self._response, self._model = opened, opened.response, model
        self._closed = False
        self._iterator = self._iterate()

    def __aiter__(self) -> AsyncIterator[ChatOutput]:
        return self

    async def __anext__(self) -> ChatOutput:
        return await anext(self._iterator)

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            await self._opened.aclose()

    async def _iterate(self) -> AsyncIterator[ChatOutput]:
        buffer = EventStreamBuffer()
        stopped, usage_received = False, False
        unconsumed_bytes = 0
        try:
            async for chunk in self._response.aiter_bytes():
                buffer.add_data(chunk)
                unconsumed_bytes += len(chunk)
                for frame in buffer:
                    assert frame.prelude is not None  # The SDK emits a frame only after parsing its complete prelude.
                    unconsumed_bytes -= frame.prelude.total_length
                    event = frame.headers.get(":event-type")
                    if frame.headers.get(":message-type") in {"exception", "error"}:
                        name = frame.headers.get(":exception-type", frame.headers.get(":error-code", ""))
                        error = (
                            ProviderRateLimitError
                            if name == "throttlingException"
                            else ProviderRequestError
                            if name == "validationException"
                            else ProviderAuthenticationError
                            if name in {"accessDeniedException", "unauthorizedException"}
                            else ProviderUnavailableError
                        )
                        raise error("Bedrock accepted stream returned a provider error")
                    data = json.loads(frame.payload)
                    delta, finish, usage, tier = None, None, None, None
                    if event == "messageStart":
                        delta = ChatMessage(role=data["role"])
                    elif event == "contentBlockStart":
                        tool = data["start"].get("toolUse")
                        if tool:
                            delta = ChatMessage(
                                tool_calls=[
                                    ToolCall(
                                        index=data["contentBlockIndex"],
                                        id=tool["toolUseId"],
                                        type="function",
                                        function=FunctionCall(name=tool["name"], arguments=""),
                                    )
                                ]
                            )
                    elif event == "contentBlockDelta":
                        value = data["delta"]
                        index = data["contentBlockIndex"]
                        if "text" in value:
                            delta = ChatMessage(content=value["text"])
                        elif "toolUse" in value:
                            delta = ChatMessage(
                                tool_calls=[
                                    ToolCall(index=index, function=FunctionCall(arguments=value["toolUse"]["input"]))
                                ]
                            )
                        elif "reasoningContent" in value:
                            reasoning = value["reasoningContent"]
                            if "redactedContent" in reasoning:
                                blocks = [{"type": "redacted_thinking", "data": reasoning["redactedContent"]}]
                            else:
                                blocks = [
                                    {
                                        "type": "thinking",
                                        "thinking": reasoning.get("text", ""),
                                        **({"signature": reasoning["signature"]} if "signature" in reasoning else {}),
                                    }
                                ]
                            delta = ChatMessage(reasoning_content=reasoning.get("text"), thinking_blocks=blocks)
                        else:
                            raise ProviderTransportError("Bedrock returned an unsupported stream content delta")
                    elif event == "messageStop":
                        if stopped:
                            raise ProviderTransportError("Bedrock stream repeated its stop receipt")
                        stopped = True
                        finish = _STOP_REASONS.get(data["stopReason"], data["stopReason"])
                    elif event == "metadata":
                        if usage_received:
                            raise ProviderTransportError("Bedrock stream repeated its usage receipt")
                        usage_received = True
                        usage = _usage(data["usage"])
                        tier = data.get("serviceTier", {}).get("type")
                    elif event != "contentBlockStop":
                        raise ProviderTransportError("Bedrock returned an unsupported stream event")
                    if delta is not None or finish is not None or usage is not None:
                        yield ChatOutput(
                            choices=[ChatChoice(delta=delta, finish_reason=finish)],
                            usage=usage,
                            model=self._model,
                            id=self._response.headers.get("x-amzn-requestid"),
                            service_tier=tier,
                            billing_evidence=ProviderBillingEvidence(
                                response_headers=dict(self._response.headers),
                                original_usage=deepcopy(data["usage"]) if event == "metadata" else None,
                            ),
                        )
            if not stopped or not usage_received or unconsumed_bytes:
                raise ProviderConnectionError("Bedrock stream ended without a stop and usage receipt")
        except httpx.TransportError as exc:
            raise ProviderConnectionError("Bedrock stream connection failed") from exc
        except (ChecksumMismatch, InvalidHeadersLength, InvalidPayloadLength, KeyError, TypeError, ValueError) as exc:
            raise ProviderTransportError("Bedrock returned malformed event-stream data") from exc
        finally:
            await self.aclose()


class BedrockChatAdapter(NativeChatTransport):
    """One async Converse/ConverseStream attempt with an externally owned shared client."""

    @staticmethod
    def _client(request: ChatRequest) -> tuple[httpx.AsyncClient, bool]:
        if request.client is not None:
            if not isinstance(request.client, httpx.AsyncClient):
                raise ProviderRequestNotSent("Bedrock chat requires a raw async HTTP client")
            return request.client, False
        return create_http_client(trust_env=False, follow_redirects=False), True

    async def _open(self, request: ChatRequest, *, stream: bool) -> ProviderHTTPResponse:
        client, own = self._client(request)
        return await open_provider_response(
            client,
            lambda transport: _http_request(request, transport, stream=stream),
            before_send=request.before_send,
            provider="Bedrock",
            stream=stream,
            owns_client=own,
        )

    async def complete(self, request: ChatRequest) -> ChatOutput:
        opened = await self._open(request, stream=False)
        try:
            try:
                return _output(opened.response.json(), request.model, opened.response.headers)
            except (KeyError, TypeError, ValueError) as exc:
                raise ProviderTransportError("Bedrock returned malformed Converse output") from exc
        finally:
            await opened.aclose()

    async def open_stream(self, request: ChatRequest) -> _BedrockStream:
        return _BedrockStream(await self._open(request, stream=True), model=request.model)
