"""Preserve exact Bedrock Converse and Anthropic stream billing evidence dropped by LiteLLM."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from functools import wraps
from hashlib import sha256
from importlib.metadata import version
import inspect
from typing import Any

from litellm.litellm_core_utils.streaming_chunk_builder_utils import ChunkProcessor
from litellm.llms.bedrock.chat.converse_transformation import AmazonConverseConfig
from litellm.llms.bedrock.chat.invoke_handler import AWSEventStreamDecoder

_PINNED_LITELLM_VERSION = "1.103.10"
_TRANSFORM_USAGE_PARAMETERS = ("self", "usage", "reasoning_content", "thinking_ran", "provider_reasoning_tokens")
_CONVERSE_CHUNK_PARAMETERS = ("self", "chunk_data")
_CALCULATE_USAGE_PARAMETERS = (
    "self",
    "chunks",
    "model",
    "completion_output",
    "messages",
    "reasoning_tokens",
    "count_prompt_tokens",
)
_TRANSFORM_USAGE_SOURCE_SHA256 = "21f0289c27ef65fb6c4ebe8caf910e9cea55d8b7899a07f4287e3fa34a09079b"
_CONVERSE_CHUNK_SOURCE_SHA256 = "3d32e34b21139a36cbb7af1d5fe08a6e35abfc965497f47a59b01ea9177ce21f"
_CALCULATE_USAGE_SOURCE_SHA256 = "f97f0ad7d3d43043e879b607fb7e148ba662d507ea80652704c0c6497d292fd6"
_ADAPTER_MARKER = "__agentflow_bedrock_exact_usage_adapter__"


class BedrockExactUsageError(RuntimeError):
    """Sanitized failure for malformed or incompatible Bedrock usage evidence."""


def _source_digest(value: Any) -> str:
    return sha256(inspect.getsource(value).encode()).hexdigest()


def _assert_pinned_litellm_surface() -> None:
    installed_version = version("litellm")
    if installed_version != _PINNED_LITELLM_VERSION:
        raise RuntimeError(
            f"Bedrock exact usage adapter requires litellm=={_PINNED_LITELLM_VERSION}; found {installed_version}"
        )

    surfaces = (
        (
            AmazonConverseConfig.transform_usage,
            _TRANSFORM_USAGE_PARAMETERS,
            _TRANSFORM_USAGE_SOURCE_SHA256,
            "AmazonConverseConfig.transform_usage",
        ),
        (
            AWSEventStreamDecoder.converse_chunk_parser,
            _CONVERSE_CHUNK_PARAMETERS,
            _CONVERSE_CHUNK_SOURCE_SHA256,
            "AWSEventStreamDecoder.converse_chunk_parser",
        ),
        (
            ChunkProcessor.calculate_usage,
            _CALCULATE_USAGE_PARAMETERS,
            _CALCULATE_USAGE_SOURCE_SHA256,
            "ChunkProcessor.calculate_usage",
        ),
    )
    for function, expected_parameters, expected_digest, label in surfaces:
        if tuple(inspect.signature(function).parameters) != expected_parameters:
            raise RuntimeError(f"LiteLLM {label} signature changed")
        if _source_digest(function) != expected_digest:
            raise RuntimeError(f"LiteLLM {label} implementation changed")


def _exact_non_negative_integer(value: Any, *, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise BedrockExactUsageError(f"Bedrock {field_name} must be a non-negative integer")
    return value


def _cache_details(usage: Any) -> list[dict[str, Any]] | None:
    if not isinstance(usage, Mapping) or "cacheDetails" not in usage:
        return None
    raw_details = usage["cacheDetails"]
    if type(raw_details) is not list:
        raise BedrockExactUsageError("Bedrock usage.cacheDetails must be a list")

    details: list[dict[str, Any]] = []
    seen_ttls: set[str] = set()
    for raw_detail in raw_details:
        if not isinstance(raw_detail, Mapping):
            raise BedrockExactUsageError("Bedrock usage.cacheDetails entries must be objects")
        ttl = raw_detail.get("ttl")
        if ttl not in {"5m", "1h"}:
            raise BedrockExactUsageError("Bedrock usage.cacheDetails contains an unsupported TTL")
        if ttl in seen_ttls:
            raise BedrockExactUsageError("Bedrock usage.cacheDetails contains a duplicate TTL")
        seen_ttls.add(ttl)
        details.append(
            {
                "ttl": ttl,
                "inputTokens": _exact_non_negative_integer(
                    raw_detail.get("inputTokens"),
                    field_name="usage.cacheDetails.inputTokens",
                ),
            }
        )

    aggregate = usage.get("cacheWriteInputTokens", 0)
    aggregate_tokens = _exact_non_negative_integer(
        aggregate,
        field_name="usage.cacheWriteInputTokens",
    )
    if sum(detail["inputTokens"] for detail in details) != aggregate_tokens:
        raise BedrockExactUsageError("Bedrock usage.cacheDetails does not equal usage.cacheWriteInputTokens")
    return details


def _usage_from_chunk(chunk: Any) -> Any | None:
    if isinstance(chunk, Mapping):
        return chunk.get("usage")
    return getattr(chunk, "usage", None)


def _copy_bedrock_evidence(source: Any, target: Any) -> None:
    details = getattr(source, "cache_details", None)
    if details is not None:
        setattr(target, "cache_details", [dict(detail) for detail in details])  # noqa: B010
    service_tier = getattr(source, "service_tier", None)
    if service_tier is not None:
        setattr(target, "service_tier", service_tier)  # noqa: B010


def install_bedrock_exact_usage_adapter() -> None:
    """Install the pinned, idempotent Bedrock Converse usage adapter."""
    if getattr(AmazonConverseConfig.transform_usage, _ADAPTER_MARKER, False):
        return

    _assert_pinned_litellm_surface()
    original_transform_usage = AmazonConverseConfig.transform_usage
    original_converse_chunk_parser = AWSEventStreamDecoder.converse_chunk_parser
    original_calculate_usage = ChunkProcessor.calculate_usage

    @wraps(original_transform_usage)
    def transform_usage(
        self: AmazonConverseConfig,
        usage: Any,
        reasoning_content: str | None = None,
        thinking_ran: bool = False,
        provider_reasoning_tokens: int | None = None,
    ) -> Any:
        details = _cache_details(usage)
        transformed = original_transform_usage(self, usage, reasoning_content, thinking_ran, provider_reasoning_tokens)
        if details is not None:
            setattr(transformed, "cache_details", details)  # noqa: B010
        return transformed

    @wraps(original_converse_chunk_parser)
    def converse_chunk_parser(
        self: AWSEventStreamDecoder,
        chunk_data: dict[str, Any],
    ) -> Any:
        transformed = original_converse_chunk_parser(self, chunk_data)
        service_tier = chunk_data.get("serviceTier")
        if service_tier is not None:
            if not isinstance(service_tier, Mapping) or service_tier.get("type") not in {
                "default",
                "flex",
                "priority",
                "reserved",
            }:
                raise BedrockExactUsageError("Bedrock stream serviceTier is invalid")
            resolved_tier = service_tier["type"]
            setattr(transformed, "service_tier", resolved_tier)  # noqa: B010
            usage = getattr(transformed, "usage", None)
            if usage is not None:
                setattr(usage, "service_tier", resolved_tier)  # noqa: B010
        return transformed

    @wraps(original_calculate_usage)
    def calculate_usage(
        self: ChunkProcessor,
        chunks: Sequence[Any],
        model: str,
        completion_output: str,
        messages: Sequence[Any] | None = None,
        reasoning_tokens: int | None = None,
        count_prompt_tokens: Callable[[], int] | None = None,
    ) -> Any:
        transformed = original_calculate_usage(
            self,
            chunks=chunks,
            model=model,
            completion_output=completion_output,
            messages=messages,
            reasoning_tokens=reasoning_tokens,
            count_prompt_tokens=count_prompt_tokens,
        )
        for chunk in reversed(chunks):
            usage = _usage_from_chunk(chunk)
            if usage is None:
                continue
            if getattr(usage, "cache_details", None) is not None or getattr(usage, "service_tier", None) is not None:
                _copy_bedrock_evidence(usage, transformed)
                break
        # Anthropic reports the 5m/1h cache-write split only on message_start;
        # the merge keeps the last chunk's (message_delta) prompt details.
        merged_details = transformed.prompt_tokens_details
        if merged_details is not None and getattr(merged_details, "cache_creation_token_details", None) is None:
            for chunk in chunks:
                details = getattr(_usage_from_chunk(chunk), "prompt_tokens_details", None)
                split = getattr(details, "cache_creation_token_details", None)
                if split is not None:
                    setattr(merged_details, "cache_creation_token_details", split)  # noqa: B010
                    break
        return transformed

    setattr(transform_usage, _ADAPTER_MARKER, True)
    setattr(converse_chunk_parser, _ADAPTER_MARKER, True)
    setattr(calculate_usage, _ADAPTER_MARKER, True)
    AmazonConverseConfig.transform_usage = transform_usage
    AWSEventStreamDecoder.converse_chunk_parser = converse_chunk_parser
    ChunkProcessor.calculate_usage = calculate_usage
