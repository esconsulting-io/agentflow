"""Preserve exact OpenRouter charges across LiteLLM's float conversion."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from functools import wraps
from importlib.metadata import version
import inspect
import json
from typing import Any

import httpx
import litellm
from litellm.llms.base_llm.base_model_iterator import BaseModelResponseIterator
from litellm.llms.openrouter.chat.transformation import (
    OpenRouterChatCompletionStreamingHandler,
    OpenrouterConfig,
)
from litellm.types.utils import ModelResponse

from framework.billing.provider_receipts import (
    PROVIDER_COST_RECEIPT_HIDDEN_KEY,
    InvalidProviderCostReceiptError,
    ProviderCostReceipt,
    attach_provider_cost_receipt,
)

_PINNED_LITELLM_VERSION = "1.111.0"
_TRANSFORM_PARAMETERS = (
    "self",
    "model",
    "raw_response",
    "model_response",
    "logging_obj",
    "request_data",
    "messages",
    "optional_params",
    "litellm_params",
    "encoding",
    "api_key",
    "json_mode",
)
_STREAM_PARAMETERS = ("self", "str_line")
_CHUNK_CREATOR_PARAMETERS = ("self", "chunk")
_ADAPTER_MARKER = "__agentflow_openrouter_exact_receipt_adapter__"


_NON_FINITE_JSON_NUMBER = object()


class OpenRouterExactReceiptStreamError(RuntimeError):
    """A sanitized stream failure that cannot trigger LiteLLM's raw-chunk wrapper."""


def _parse_constant(_value: str) -> object:
    return _NON_FINITE_JSON_NUMBER


def _receipt_from_json(content: bytes | str, *, source: str) -> ProviderCostReceipt | None:
    try:
        payload = json.loads(
            content,
            parse_float=Decimal,
            parse_int=Decimal,
            parse_constant=_parse_constant,
        )
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None

    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict) or "cost" not in usage:
        return None

    amount = usage["cost"]
    if type(amount) is not Decimal or not amount.is_finite() or amount < 0:
        raise InvalidProviderCostReceiptError("OpenRouter chat response contained an invalid usage.cost")
    reference = payload.get("id") if isinstance(payload, dict) else None
    return ProviderCostReceipt(
        total_cost_usd=amount,
        source=source,
        reference=reference if isinstance(reference, str) and reference else None,
    )


def _assert_pinned_litellm_surface() -> None:
    installed_version = version("litellm")
    if installed_version != _PINNED_LITELLM_VERSION:
        raise RuntimeError(
            f"OpenRouter exact receipt adapter requires litellm=={_PINNED_LITELLM_VERSION}; found {installed_version}"
        )

    transform = OpenrouterConfig.transform_response
    if tuple(inspect.signature(transform).parameters) != _TRANSFORM_PARAMETERS:
        raise RuntimeError("LiteLLM OpenrouterConfig.transform_response signature changed")

    stream_handler = OpenRouterChatCompletionStreamingHandler._handle_string_chunk
    if tuple(inspect.signature(stream_handler).parameters) != _STREAM_PARAMETERS:
        raise RuntimeError("LiteLLM OpenRouter streaming handler signature changed")
    if inspect.unwrap(stream_handler) is not inspect.unwrap(BaseModelResponseIterator._handle_string_chunk):
        raise RuntimeError("LiteLLM OpenRouter streaming handler inheritance changed")

    chunk_creator = litellm.CustomStreamWrapper.chunk_creator
    if tuple(inspect.signature(chunk_creator).parameters) != _CHUNK_CREATOR_PARAMETERS:
        raise RuntimeError("LiteLLM CustomStreamWrapper.chunk_creator signature changed")


def install_openrouter_exact_receipt_adapter() -> None:
    """Install the pinned, idempotent OpenRouter chat receipt adapter."""
    if getattr(OpenrouterConfig.transform_response, _ADAPTER_MARKER, False):
        return

    _assert_pinned_litellm_surface()
    original_transform = OpenrouterConfig.transform_response
    original_stream_handler = OpenRouterChatCompletionStreamingHandler._handle_string_chunk
    original_chunk_creator = litellm.CustomStreamWrapper.chunk_creator

    @wraps(original_transform)
    def transform_response(
        self: OpenrouterConfig,
        model: str,
        raw_response: httpx.Response,
        model_response: ModelResponse,
        logging_obj: Any,
        request_data: dict[str, Any],
        messages: list[Any],
        optional_params: dict[str, Any],
        litellm_params: dict[str, Any],
        encoding: Any,
        api_key: str | None = None,
        json_mode: bool | None = None,
    ) -> ModelResponse:
        receipt = _receipt_from_json(raw_response.content, source="chat_response.usage.cost")
        transformed = original_transform(
            self,
            model=model,
            raw_response=raw_response,
            model_response=model_response,
            logging_obj=logging_obj,
            request_data=request_data,
            messages=messages,
            optional_params=optional_params,
            litellm_params=litellm_params,
            encoding=encoding,
            api_key=api_key,
            json_mode=json_mode,
        )
        if receipt is not None:
            attach_provider_cost_receipt(transformed, receipt)
        return transformed

    @wraps(original_stream_handler)
    def handle_string_chunk(
        self: OpenRouterChatCompletionStreamingHandler,
        str_line: str,
    ) -> Any:
        raw_json = litellm.CustomStreamWrapper._strip_sse_data_from_chunk(str_line)
        try:
            receipt = _receipt_from_json(raw_json, source="chat_stream.usage.cost") if raw_json is not None else None
        except InvalidProviderCostReceiptError:
            raise OpenRouterExactReceiptStreamError("OpenRouter streaming exact cost receipt is invalid") from None
        chunk = original_stream_handler(self, str_line)
        if receipt is not None:
            attach_provider_cost_receipt(chunk, receipt)
        return chunk

    @wraps(original_chunk_creator)
    def chunk_creator(self: litellm.CustomStreamWrapper, chunk: Any) -> Any:
        # LiteLLM rebuilds every yielded chunk from scratch and drops the hidden
        # params the streaming handler attached the receipt to. It spreads the
        # wrapper's init-time ``_base_hidden_params`` snapshot into each rebuilt
        # chunk, so parking the receipt there carries it to accounting. OpenRouter
        # bills in a chunk after the one carrying ``finish_reason``, which LiteLLM
        # refuses to rebuild at all: only the terminal usage chunk it synthesizes
        # at end of stream is left to carry the receipt.
        receipt = getattr(chunk, "_hidden_params", {}).get(PROVIDER_COST_RECEIPT_HIDDEN_KEY)
        if receipt is not None:
            attach_provider_cost_receipt(self, receipt)
            self._base_hidden_params[PROVIDER_COST_RECEIPT_HIDDEN_KEY] = self._hidden_params[
                PROVIDER_COST_RECEIPT_HIDDEN_KEY
            ]
        return original_chunk_creator(self, chunk)

    setattr(transform_response, _ADAPTER_MARKER, True)
    setattr(handle_string_chunk, _ADAPTER_MARKER, True)
    setattr(chunk_creator, _ADAPTER_MARKER, True)
    OpenrouterConfig.transform_response = transform_response
    OpenRouterChatCompletionStreamingHandler._handle_string_chunk = handle_string_chunk
    litellm.CustomStreamWrapper.chunk_creator = chunk_creator


# The capture also survives a rejected answer transform, so charged malformed answers can be settled.


@dataclass
class OpenRouterDecisionCapture:
    receipt: ProviderCostReceipt | None = None
    content: bytes | None = None


_decision_capture: ContextVar[OpenRouterDecisionCapture | None] = ContextVar(
    "openrouter_decision_capture", default=None
)


@contextmanager
def capture_openrouter_decision_response() -> Iterator[OpenRouterDecisionCapture]:
    """Capture raw decision charge evidence before SDK parsing, scoped to one provider attempt."""
    from litellm.llms.openrouter.decisions.transformation import OpenRouterDecisionsConfig

    if not getattr(OpenRouterDecisionsConfig.transform_decisions_response, _ADAPTER_MARKER, False):
        _assert_pinned_litellm_surface()
        original = OpenRouterDecisionsConfig.transform_decisions_response
        if tuple(inspect.signature(original).parameters) != (
            "self",
            "model",
            "custom_llm_provider",
            "raw_response",
            "request",
        ):
            raise RuntimeError("LiteLLM decision response transform signature changed")

        @wraps(original)
        def transform(self, model, custom_llm_provider, raw_response, request):
            capture = _decision_capture.get()
            if capture is not None:
                capture.content = raw_response.content
                capture.receipt = _receipt_from_json(raw_response.content, source="decision_response.usage.cost")
            return original(self, model, custom_llm_provider, raw_response, request)

        setattr(transform, _ADAPTER_MARKER, True)
        OpenRouterDecisionsConfig.transform_decisions_response = transform
    capture = OpenRouterDecisionCapture()
    token = _decision_capture.set(capture)
    try:
        yield capture
    finally:
        _decision_capture.reset(token)
