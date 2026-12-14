"""Framework-owned chat transport contracts, independent of provider SDK objects."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from framework.billing.provider_receipts import (
    PROVIDER_COST_RECEIPT_HIDDEN_KEY,
    ProviderBillingEvidence,
    ProviderCostReceipt,
)
from framework.llm.http_client import get_shared_http_client
from framework.llm.provider_request import NativeRequestObserver
from framework.llm.providers.errors import ProviderRequestNotSent
from framework.llm.usage_helpers import usage_field
from framework.llm.utils import extract_provider

JSON_OBJECT_INSTRUCTION = "Return exactly one JSON object."


def with_json_object_instruction(messages: list[dict]) -> list[dict]:
    """Keep the first durable system message in place for provider prompt caching."""
    index = next(
        (
            i + 1
            for i, message in enumerate(messages)
            if isinstance(message, dict) and message.get("role") in {"system", "developer"}
        ),
        0,
    )
    return [*messages[:index], {"role": "system", "content": JSON_OBJECT_INSTRUCTION}, *messages[index:]]


@dataclass(frozen=True)
class ChatRequest:
    model: str
    parameters: Mapping[str, Any]
    client: object | None = None
    before_send: NativeRequestObserver | None = None

    def __post_init__(self) -> None:
        if self.parameters.get("model", self.model) != self.model:
            raise ValueError("Chat request model differs from its resolved transport model")
        for name in ("extra_body", "extra_headers"):
            if name in self.parameters:
                value = self.parameters[name]
                if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
                    raise ProviderRequestNotSent(f"Chat {name} must be an object with string keys")
                if name == "extra_headers" and any(not isinstance(header, str) for header in value.values()):
                    raise ProviderRequestNotSent("Chat extra_headers values must be strings")
        for name in ("base_url", "api_base"):
            if name in self.parameters:
                value = self.parameters[name]
                if not isinstance(value, str) or not value or value != value.strip():
                    raise ProviderRequestNotSent(f"Chat {name} must be a non-empty, unpadded string")

    def require_supported_parameters(self, provider: str, allowed: set[str]) -> None:
        unexpected = {key for key, value in self.parameters.items() if key not in allowed and value is not None}
        if unexpected:
            raise ProviderRequestNotSent(f"Unsupported {provider} request parameters: {', '.join(sorted(unexpected))}")


@dataclass
class FunctionCall:
    name: str | None = None
    arguments: str | None = None


@dataclass
class ToolCall:
    function: FunctionCall | None = None
    id: str | None = None
    index: int | None = None
    type: str | None = None
    provider_specific_fields: dict[str, Any] | None = None
    # Argument framing is progress evidence; only the completed response admits execution.
    arguments_complete: bool | None = None


@dataclass
class ChatMessage:
    content: str | None = None
    role: str | None = None
    tool_calls: list[ToolCall] | None = None
    reasoning_content: str | None = None
    # Provider-native replay sequence; the producing model's provenance fences its reuse.
    thinking_blocks: list[dict[str, Any]] | None = None
    provider_specific_fields: dict[str, Any] | None = None
    annotations: list[dict[str, Any]] | None = None
    refusal: str | None = None


@dataclass
class ChatChoice:
    index: int = 0
    message: ChatMessage | None = None
    delta: ChatMessage | None = None
    finish_reason: str | None = None
    logprobs: dict[str, Any] | None = None


@dataclass
class ChatOutput:
    choices: list[ChatChoice]
    usage: dict[str, Any] | None = None
    model: str | None = None
    id: str | None = None
    created: int | None = None
    object: str | None = None
    service_tier: str | None = None
    system_fingerprint: str | None = None
    billing_evidence: ProviderBillingEvidence = field(default_factory=ProviderBillingEvidence)

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("billing_evidence")
        for choice in payload["choices"]:
            for channel in ("message", "delta"):
                message = choice[channel]
                if message is not None:
                    for call in message.get("tool_calls") or []:
                        call.pop("arguments_complete")  # Framework progress state is not a provider response field.
            if choice["message"] is not None:
                choice.pop("delta")
            elif choice["delta"] is not None:
                choice.pop("message")
            if choice["logprobs"] is None:
                choice.pop("logprobs")
        if kwargs.get("exclude_none"):
            return _without_none(payload)
        return payload


def _without_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_none(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_without_none(item) for item in value]
    return value


class ChatStream(Protocol):
    def __aiter__(self) -> AsyncIterator[ChatOutput]: ...
    async def aclose(self) -> None: ...


class NativeChatTransport:
    """Native adapters observe the final HTTP request and return an accepted stream."""

    native_wire = True

    @staticmethod
    def request_client(_model: str, /) -> Any:
        return get_shared_http_client()


class ChatAdapter(Protocol):
    native_wire: bool

    def request_client(self, model: str, /) -> Any: ...
    async def complete(self, request: ChatRequest) -> ChatOutput: ...
    async def open_stream(self, request: ChatRequest) -> ChatStream: ...


@runtime_checkable
class InputTokenCounter(Protocol):
    """Optional free provider preflight; never used by local history counting."""

    async def count_input_tokens(self, request: ChatRequest) -> int: ...


def _data(value: Any) -> Any:
    """Copy SDK data while refusing SDK objects at the framework boundary."""
    if value is None or isinstance(value, (str, int, float, bool, Decimal)):
        return value
    if isinstance(value, Mapping):
        return {key: _data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_data(item) for item in value]
    if hasattr(value, "model_dump"):
        return _data(value.model_dump())
    if hasattr(value, "__dict__"):
        return _data(vars(value))
    raise TypeError(f"Unsupported provider data value: {type(value).__name__}")


def _message(value: Any) -> ChatMessage | None:
    if value is None:
        return None
    calls = usage_field(value, "tool_calls")
    return ChatMessage(
        content=usage_field(value, "content"),
        role=usage_field(value, "role"),
        reasoning_content=usage_field(value, "reasoning_content"),
        thinking_blocks=_data(usage_field(value, "thinking_blocks")),
        provider_specific_fields=_data(usage_field(value, "provider_specific_fields")),
        annotations=_data(usage_field(value, "annotations")),
        refusal=usage_field(value, "refusal"),
        tool_calls=[
            ToolCall(
                id=usage_field(call, "id"),
                index=usage_field(call, "index"),
                type=usage_field(call, "type"),
                function=FunctionCall(
                    name=usage_field(usage_field(call, "function"), "name"),
                    arguments=usage_field(usage_field(call, "function"), "arguments"),
                )
                if usage_field(call, "function") is not None
                else None,
                provider_specific_fields=_data(usage_field(call, "provider_specific_fields")),
            )
            for call in calls
        ]
        if calls is not None
        else None,
    )


def project_chat_output(value: Any) -> ChatOutput:
    hidden = getattr(value, "_hidden_params", {})
    receipt = hidden.get(PROVIDER_COST_RECEIPT_HIDDEN_KEY)
    if receipt is not None and not isinstance(receipt, ProviderCostReceipt):
        raise TypeError("Provider exact receipt must use the framework receipt contract")
    original = hidden.get("original_response")
    return ChatOutput(
        choices=[
            ChatChoice(
                index=usage_field(choice, "index") or 0,
                message=_message(usage_field(choice, "message")),
                delta=_message(usage_field(choice, "delta")),
                finish_reason=usage_field(choice, "finish_reason"),
                logprobs=_data(usage_field(choice, "logprobs")),
            )
            for choice in usage_field(value, "choices") or []
        ],
        usage=_data(usage_field(value, "usage")),
        model=usage_field(value, "model"),
        id=usage_field(value, "id"),
        created=usage_field(value, "created"),
        object=usage_field(value, "object"),
        service_tier=usage_field(value, "service_tier"),
        system_fingerprint=usage_field(value, "system_fingerprint"),
        billing_evidence=ProviderBillingEvidence(
            receipt=receipt,
            response_headers=_data(hidden.get("additional_headers", {})),
            original_usage=_data(usage_field(original, "usage")) if original is not None else None,
        ),
    )


def chat_adapter_for_model(model: str) -> ChatAdapter:
    """Select the chat transport using the resolved provider, independently of Responses."""

    provider = extract_provider(model)
    if not provider:
        raise ValueError("Chat adapter selection requires a provider-qualified model")
    if provider == "anthropic":
        from framework.llm.providers.anthropic import (  # noqa: PLC0415  # LAYER-1: cycle via framework.llm.providers.anthropic
            AnthropicChatAdapter,
        )

        return AnthropicChatAdapter()
    if provider == "bedrock":
        from framework.llm.providers.bedrock import (  # noqa: PLC0415  # LAYER-1: cycle via framework.llm.providers.bedrock
            BedrockChatAdapter,
        )

        return BedrockChatAdapter()
    if provider == "xai":
        from framework.llm.providers.xai import (  # noqa: PLC0415  # LAYER-1: cycle via framework.llm.providers.xai
            XAIChatAdapter,
        )

        return XAIChatAdapter()
    if provider == "openrouter":
        from framework.llm.providers.openrouter import (  # noqa: PLC0415  # LAYER-1: cycle via framework.llm.providers.openrouter
            OpenRouterChatAdapter,
        )

        return OpenRouterChatAdapter()
    from framework.llm.providers.litellm_transport import (  # noqa: PLC0415  # LAYER-1: cycle via framework.llm.providers.litellm_transport
        LiteLLMChatAdapter,
    )

    return LiteLLMChatAdapter()
