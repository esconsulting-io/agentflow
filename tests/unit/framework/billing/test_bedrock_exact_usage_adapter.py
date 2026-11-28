from __future__ import annotations

from unittest.mock import MagicMock

import httpx
from litellm.litellm_core_utils.streaming_chunk_builder_utils import ChunkProcessor
from litellm.llms.bedrock.chat.converse_transformation import AmazonConverseConfig
from litellm.llms.bedrock.chat.invoke_handler import AWSEventStreamDecoder
from litellm.types.utils import ModelResponse, ModelResponseStream
import pytest

from framework.billing.bedrock_exact_usage_adapter import (
    BedrockExactUsageError,
    install_bedrock_exact_usage_adapter,
)
from framework.llm.litellm_service import _extract_cache_tokens

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _usage(**overrides: object) -> dict[str, object]:
    usage: dict[str, object] = {
        "inputTokens": 11,
        "outputTokens": 3,
        "totalTokens": 14,
        "cacheReadInputTokens": 5,
        "cacheWriteInputTokens": 9,
        "cacheDetails": [
            {"ttl": "1h", "inputTokens": 7},
            {"ttl": "5m", "inputTokens": 2},
        ],
    }
    usage.update(overrides)
    return usage


def test_real_pinned_transform_preserves_exact_cache_ttl_counts() -> None:
    install_bedrock_exact_usage_adapter()

    transformed = AmazonConverseConfig().transform_usage(_usage())

    assert transformed.prompt_tokens == 25
    assert transformed.cache_read_input_tokens == 5
    assert transformed.cache_creation_input_tokens == 9
    assert transformed.cache_details == [
        {"ttl": "1h", "inputTokens": 7},
        {"ttl": "5m", "inputTokens": 2},
    ]
    assert all(type(detail["inputTokens"]) is int for detail in transformed.cache_details)


def test_agentflow_recovers_exact_non_cached_and_per_ttl_quantities() -> None:
    install_bedrock_exact_usage_adapter()

    transformed = AmazonConverseConfig().transform_usage(_usage())
    cache_tokens = _extract_cache_tokens(transformed)

    assert transformed.prompt_tokens - cache_tokens.cache_read_tokens - cache_tokens.cache_creation_tokens == 11
    assert cache_tokens.cache_read_tokens == 5
    assert cache_tokens.cache_creation_tokens == 9
    assert cache_tokens.cache_write_1h_tokens == 7
    assert cache_tokens.cache_write_5m_tokens == 2
    assert cache_tokens.ttl_breakdown_present is True


@pytest.mark.parametrize(("provider_tokens", "expected_tokens"), [(None, None), (2, 2)])
def test_usage_adapter_preserves_provider_reasoning_evidence(provider_tokens, expected_tokens) -> None:
    install_bedrock_exact_usage_adapter()

    transformed = AmazonConverseConfig().transform_usage(
        _usage(), thinking_ran=True, provider_reasoning_tokens=provider_tokens
    )

    assert transformed.completion_tokens_details.reasoning_tokens == expected_tokens


def test_real_nonstream_converse_response_retains_cache_details_and_resolved_tier() -> None:
    install_bedrock_exact_usage_adapter()
    raw_response = httpx.Response(
        200,
        json={
            "output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}},
            "stopReason": "end_turn",
            "usage": _usage(),
            "metrics": {"latencyMs": 1},
            "serviceTier": {"type": "priority"},
        },
    )

    result = AmazonConverseConfig()._transform_response(
        model="anthropic.claude-test-v1:0",
        response=raw_response,
        model_response=ModelResponse(),
        stream=False,
        logging_obj=MagicMock(),
        optional_params={},
        api_key="",
        data={},
        messages=[],
        encoding=MagicMock(),
    )

    assert result.service_tier == "priority"
    assert result.usage.cache_details[0] == {"ttl": "1h", "inputTokens": 7}


def test_real_stream_decoder_preserves_cache_details_and_resolved_tier() -> None:
    install_bedrock_exact_usage_adapter()
    decoder = AWSEventStreamDecoder(model="anthropic.claude-test-v1:0")

    chunk = decoder.converse_chunk_parser(
        {
            "usage": _usage(),
            "metrics": {"latencyMs": 1},
            "serviceTier": {"type": "flex"},
        }
    )

    assert chunk.service_tier == "flex"
    assert chunk.usage.service_tier == "flex"
    assert chunk.usage.cache_details == [
        {"ttl": "1h", "inputTokens": 7},
        {"ttl": "5m", "inputTokens": 2},
    ]


def test_stream_chunk_builder_usage_retains_bedrock_evidence() -> None:
    install_bedrock_exact_usage_adapter()
    usage = AmazonConverseConfig().transform_usage(_usage())
    usage.service_tier = "priority"
    chunk = ModelResponseStream(model="anthropic.claude-test-v1:0", choices=[], usage=usage)

    combined = ChunkProcessor([chunk], messages=[]).calculate_usage(
        chunks=[chunk],
        model="anthropic.claude-test-v1:0",
        completion_output="",
        messages=[],
    )

    assert combined.cache_creation_input_tokens == 9
    assert combined.cache_read_input_tokens == 5
    assert combined.cache_details == usage.cache_details
    assert combined.service_tier == "priority"


@pytest.mark.parametrize("reported_zero", [True, False], ids=["provider-zero", "missing-usage"])
def test_stream_usage_adapter_estimates_only_missing_usage(reported_zero: bool) -> None:
    install_bedrock_exact_usage_adapter()
    usage = AmazonConverseConfig().transform_usage(
        _usage(inputTokens=0, cacheReadInputTokens=0, cacheWriteInputTokens=0, cacheDetails=[])
    )
    chunk = ModelResponseStream(
        model="anthropic.claude-test-v1:0", choices=[], **({"usage": usage} if reported_zero else {})
    )
    counter = MagicMock(return_value=11)

    combined = ChunkProcessor([chunk], messages=[]).calculate_usage(
        chunks=[chunk],
        model="anthropic.claude-test-v1:0",
        completion_output="",
        messages=[],
        count_prompt_tokens=counter,
    )

    if reported_zero:
        counter.assert_not_called()
        assert combined.prompt_tokens == 0
        assert combined.completion_tokens == 3
        assert combined.total_tokens == 3
    else:
        counter.assert_called_once_with()
        assert combined.prompt_tokens == 11
        assert combined.completion_tokens == 0
        assert combined.total_tokens == 11


@pytest.mark.parametrize(
    "overrides",
    [
        {"cacheDetails": [{"ttl": "1h", "inputTokens": 8}]},
        {"cacheDetails": [{"ttl": "1h", "inputTokens": True}, {"ttl": "5m", "inputTokens": 8}]},
        {"cacheDetails": [{"ttl": "30m", "inputTokens": 9}]},
        {"cacheDetails": [{"ttl": "5m", "inputTokens": 4}, {"ttl": "5m", "inputTokens": 5}]},
    ],
)
def test_malformed_or_inconsistent_cache_details_fail_closed(overrides: dict[str, object]) -> None:
    install_bedrock_exact_usage_adapter()

    with pytest.raises(BedrockExactUsageError, match="Bedrock usage.cacheDetails"):
        AmazonConverseConfig().transform_usage(_usage(**overrides))


def test_invalid_stream_service_tier_fails_closed_without_response_content() -> None:
    install_bedrock_exact_usage_adapter()
    decoder = AWSEventStreamDecoder(model="anthropic.claude-test-v1:0")

    with pytest.raises(BedrockExactUsageError, match="serviceTier is invalid") as exc_info:
        decoder.converse_chunk_parser(
            {
                "usage": _usage(),
                "serviceTier": {"type": "unknown-sensitive-tier"},
            }
        )

    assert "unknown-sensitive-tier" not in str(exc_info.value)


def test_missing_cache_details_remains_absent_for_non_cache_write() -> None:
    install_bedrock_exact_usage_adapter()
    usage = _usage(cacheWriteInputTokens=0)
    del usage["cacheDetails"]

    transformed = AmazonConverseConfig().transform_usage(usage)

    assert not hasattr(transformed, "cache_details")


def test_install_is_idempotent() -> None:
    install_bedrock_exact_usage_adapter()
    first_transform = AmazonConverseConfig.transform_usage
    first_stream = AWSEventStreamDecoder.converse_chunk_parser
    first_builder = ChunkProcessor.calculate_usage

    install_bedrock_exact_usage_adapter()

    assert AmazonConverseConfig.transform_usage is first_transform
    assert AWSEventStreamDecoder.converse_chunk_parser is first_stream
    assert ChunkProcessor.calculate_usage is first_builder
