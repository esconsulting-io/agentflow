"""Unit tests for ``_apply_anthropic_tool_cache`` and ``_extract_cache_tokens``.

These guard the tool-definition cache breakpoint that stacks on top of the
system-message breakpoint shipped in PR #204, and the provider-usage
parsing that feeds per-turn cache-hit metrics.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.llm._prompt_cache import (
    _apply_anthropic_tool_cache,
    resolve_anthropic_cache_ttls,
)
from framework.llm.litellm_service import (
    LiteLLMService,
    _extract_cache_tokens,
)
from framework.models.executable import ExecutionContext

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _short_ttl(monkeypatch):
    """Pin short-TTL marker so assertions on ``{"type": "ephemeral"}`` stay
    deterministic regardless of the project-wide default flipping.
    """
    monkeypatch.setenv("ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL", "5m")
    yield


# ---------------------------------------------------------------------------
# _apply_anthropic_tool_cache
# ---------------------------------------------------------------------------


def _openai_tool(name: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": f"Tool {name}",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }


def _responses_tool(name: str) -> dict:
    return {
        "type": "function",
        "name": name,
        "description": f"Tool {name}",
        "parameters": {"type": "object", "properties": {}, "required": []},
    }


def test_tool_cache_noop_for_openai_preserves_reference():
    tools = [_openai_tool("a"), _openai_tool("b")]
    result = _apply_anthropic_tool_cache(tools, "openai/gpt-5.4", ttls=resolve_anthropic_cache_ttls("openai/gpt-5.4"))
    assert result is tools  # reference preserved, no allocation


def test_tool_cache_noop_for_xai_preserves_reference():
    tools = [_openai_tool("a")]
    result = _apply_anthropic_tool_cache(tools, "xai/grok-4", ttls=resolve_anthropic_cache_ttls("xai/grok-4"))
    assert result is tools


def test_tool_cache_noop_for_gemini_preserves_reference():
    tools = [_openai_tool("a")]
    result = _apply_anthropic_tool_cache(
        tools, "gemini/gemini-3.1-pro-preview", ttls=resolve_anthropic_cache_ttls("gemini/gemini-3.1-pro-preview")
    )
    assert result is tools


def test_tool_cache_noop_for_empty_list():
    assert (
        _apply_anthropic_tool_cache(
            [],
            "anthropic/claude-sonnet-4-5-20250929",
            ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
        )
        == []
    )


def test_tool_cache_noop_for_none():
    assert (
        _apply_anthropic_tool_cache(
            None,
            "anthropic/claude-sonnet-4-5-20250929",
            ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
        )
        is None
    )


def test_tool_cache_marks_last_tool_for_anthropic_openai_shape():
    tools = [_openai_tool("alpha"), _openai_tool("beta"), _openai_tool("gamma")]
    result = _apply_anthropic_tool_cache(
        tools,
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )

    # A new list is returned so the caller's tools aren't mutated.
    assert result is not tools
    assert len(result) == 3

    # First two tools keep their original dict references — zero-copy.
    assert result[0] is tools[0]
    assert result[1] is tools[1]

    # Last tool is a fresh dict carrying cache_control plus original fields.
    assert result[2] is not tools[2]
    assert result[2]["type"] == "function"
    assert result[2]["function"] == tools[2]["function"]
    assert result[2]["cache_control"] == {"type": "ephemeral"}


def test_tool_cache_marks_last_tool_for_bedrock_claude():
    tools = [_openai_tool("alpha"), _openai_tool("beta")]
    result = _apply_anthropic_tool_cache(
        tools,
        "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0",
        ttls=resolve_anthropic_cache_ttls("bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0"),
    )

    assert result is not tools
    assert result[0] is tools[0]
    assert result[1] is not tools[1]
    assert result[1]["cache_control"] == {"type": "ephemeral"}


def test_tool_cache_noop_for_uncacheable_bedrock_claude_preserves_reference():
    tools = [_openai_tool("a")]
    result = _apply_anthropic_tool_cache(
        tools,
        "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
        ttls=resolve_anthropic_cache_ttls("bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0"),
    )
    assert result is tools


def test_tool_cache_marks_last_tool_for_anthropic_responses_shape():
    tools = [_responses_tool("alpha"), _responses_tool("beta")]
    result = _apply_anthropic_tool_cache(
        tools,
        "anthropic/claude-haiku-4-5-20251001",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-haiku-4-5-20251001"),
    )

    assert result is not tools
    assert result[0] is tools[0]
    assert result[1] is not tools[1]
    assert result[1]["name"] == "beta"
    assert result[1]["cache_control"] == {"type": "ephemeral"}


def test_tool_cache_does_not_mutate_original_tool_dict():
    """The helper must never poison the shared Tool._tool_definition cache."""
    original = _openai_tool("stable")
    snapshot = {
        "type": original["type"],
        "function_name": original["function"]["name"],
    }
    tools = [original]

    _apply_anthropic_tool_cache(
        tools,
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )

    assert "cache_control" not in original
    assert original["type"] == snapshot["type"]
    assert original["function"]["name"] == snapshot["function_name"]


def test_tool_cache_single_entry_list():
    tools = [_openai_tool("only")]
    result = _apply_anthropic_tool_cache(
        tools,
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    assert len(result) == 1
    assert result[0]["cache_control"] == {"type": "ephemeral"}
    assert result[0] is not tools[0]


def test_tool_cache_skips_non_dict_last_entry():
    """Defensive: if a malformed list ends with a non-dict, leave untouched."""
    malformed: list = [_openai_tool("a"), "not_a_dict"]
    result = _apply_anthropic_tool_cache(
        malformed,
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )
    assert result is malformed


# ---------------------------------------------------------------------------
# _extract_cache_tokens
# ---------------------------------------------------------------------------


def test_extract_cache_tokens_handles_none():
    cache_usage = _extract_cache_tokens(None)
    assert (cache_usage.cache_read_tokens, cache_usage.cache_creation_tokens) == (0, 0)


def test_extract_cache_tokens_anthropic_flat_attrs():
    usage = SimpleNamespace(
        input_tokens=1000,
        output_tokens=200,
        cache_read_input_tokens=800,
        cache_creation_input_tokens=50,
    )
    cache_usage = _extract_cache_tokens(usage)
    assert (cache_usage.cache_read_tokens, cache_usage.cache_creation_tokens) == (800, 50)


def test_extract_cache_tokens_anthropic_flat_dict():
    usage = {
        "input_tokens": 1000,
        "output_tokens": 200,
        "cache_read_input_tokens": 900,
        "cache_creation_input_tokens": 100,
    }
    cache_usage = _extract_cache_tokens(usage)
    assert (cache_usage.cache_read_tokens, cache_usage.cache_creation_tokens) == (900, 100)


def test_extract_cache_tokens_openai_nested_prompt_tokens_details():
    usage = SimpleNamespace(
        prompt_tokens=500,
        completion_tokens=200,
        prompt_tokens_details=SimpleNamespace(cached_tokens=400),
    )
    cache_usage = _extract_cache_tokens(usage)
    assert (cache_usage.cache_read_tokens, cache_usage.cache_creation_tokens) == (400, 0)


def test_extract_cache_tokens_openai_nested_dict_shape():
    usage = {
        "prompt_tokens": 500,
        "completion_tokens": 200,
        "prompt_tokens_details": {"cached_tokens": 320},
    }
    cache_usage = _extract_cache_tokens(usage)
    assert (cache_usage.cache_read_tokens, cache_usage.cache_creation_tokens) == (320, 0)


def test_extract_cache_tokens_openai_responses_input_tokens_details():
    """OpenAI Responses API uses ``input_tokens_details`` instead of
    ``prompt_tokens_details``.
    """
    usage = SimpleNamespace(
        input_tokens=500,
        output_tokens=200,
        input_tokens_details=SimpleNamespace(cached_tokens=410),
    )
    cache_usage = _extract_cache_tokens(usage)
    assert (cache_usage.cache_read_tokens, cache_usage.cache_creation_tokens) == (410, 0)


def test_extract_cache_tokens_no_cache_fields():
    usage = SimpleNamespace(input_tokens=100, output_tokens=50)
    cache_usage = _extract_cache_tokens(usage)
    assert (cache_usage.cache_read_tokens, cache_usage.cache_creation_tokens) == (0, 0)


def test_extract_cache_tokens_invalid_types_raise():
    usage = SimpleNamespace(
        cache_read_input_tokens="not-a-number",
        cache_creation_input_tokens=None,
    )
    with pytest.raises(ValueError, match="cache_read_input_tokens"):
        _extract_cache_tokens(usage)


def test_extract_cache_tokens_prefers_anthropic_over_openai_when_both_present():
    """Mixed shapes (defensive): Anthropic flat fields win since they are the
    more authoritative signal when both exist, and Anthropic's usage never
    includes the OpenAI nested details struct in practice.
    """
    usage = SimpleNamespace(
        cache_read_input_tokens=900,
        cache_creation_input_tokens=100,
        prompt_tokens_details=SimpleNamespace(cached_tokens=111),
    )
    cache_usage = _extract_cache_tokens(usage)
    assert (cache_usage.cache_read_tokens, cache_usage.cache_creation_tokens) == (900, 100)


def test_extract_cache_tokens_anthropic_chat_completions_real_litellm_usage():
    """Parse the genuine litellm ``Usage`` object that the Anthropic
    chat-completions bridge produces for a cached request (the common
    Anthropic path).

    Built via the installed litellm's ``AnthropicConfig.calculate_usage``
    — the exact transform used for both streaming and non-streaming
    Anthropic chat-completions — so this fails if litellm relocates the
    cache-write counter. Missing ``cache_creation_tokens`` here would bill
    cache writes at the full input rate and corrupt the cache
    hit/partial/miss classification.
    """
    from litellm.llms.anthropic.chat.transformation import AnthropicConfig

    usage = AnthropicConfig().calculate_usage(
        usage_object={
            "input_tokens": 50,
            "output_tokens": 200,
            "cache_creation_input_tokens": 1024,
            "cache_read_input_tokens": 512,
        },
        reasoning_content=None,
        speed=None,
    )

    cache_usage = _extract_cache_tokens(usage)
    assert cache_usage.cache_read_tokens == 512
    assert cache_usage.cache_creation_tokens == 1024


def test_extract_cache_tokens_anthropic_real_litellm_usage_preserves_ttl_breakdown():
    from litellm.llms.anthropic.chat.transformation import AnthropicConfig

    usage = AnthropicConfig().calculate_usage(
        usage_object={
            "input_tokens": 50,
            "output_tokens": 200,
            "cache_creation_input_tokens": 1024,
            "cache_read_input_tokens": 512,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 324,
                "ephemeral_1h_input_tokens": 700,
            },
        },
        reasoning_content=None,
        speed=None,
    )

    cache_usage = _extract_cache_tokens(usage)

    assert cache_usage.cache_creation_tokens == 1024
    assert cache_usage.cache_write_5m_tokens == 324
    assert cache_usage.cache_write_1h_tokens == 700
    assert cache_usage.ttl_breakdown_present is True


def test_extract_cache_tokens_bedrock_cache_details_preserves_mixed_ttls():
    cache_usage = _extract_cache_tokens(
        {
            "cacheReadInputTokens": 512,
            "cacheWriteInputTokens": 1024,
            "cacheDetails": [
                {"ttl": "5m", "inputTokens": 324},
                {"ttl": "1h", "inputTokens": 700},
            ],
        }
    )

    assert cache_usage.cache_creation_tokens == 1024
    assert cache_usage.cache_write_5m_tokens == 324
    assert cache_usage.cache_write_1h_tokens == 700
    assert cache_usage.ttl_breakdown_present is True


def test_extract_cache_tokens_rejects_ttl_breakdown_that_disagrees_with_aggregate():
    with pytest.raises(ValueError, match="does not equal"):
        _extract_cache_tokens(
            {
                "cache_creation_input_tokens": 1025,
                "cacheDetails": [
                    {"ttl": "5m", "inputTokens": 324},
                    {"ttl": "1h", "inputTokens": 700},
                ],
            }
        )


def test_extract_cache_tokens_anthropic_nested_creation_when_flat_attr_absent():
    """The exact mis-billing scenario M8 fixes: the flat
    ``cache_creation_input_tokens`` attribute is gone (litellm's
    pass-through ``params`` loop is documented as unstable) but the nested
    ``prompt_tokens_details.cache_creation_tokens`` — which litellm
    populates unconditionally — still carries the cache-write count.

    Pre-fix this returned ``(N, 0)`` and billed every cached write as a
    full-rate input token.
    """
    usage = SimpleNamespace(
        prompt_tokens=1586,
        completion_tokens=200,
        prompt_tokens_details=SimpleNamespace(
            cached_tokens=512,
            cache_creation_tokens=1024,
        ),
    )
    cache_usage = _extract_cache_tokens(usage)
    assert (cache_usage.cache_read_tokens, cache_usage.cache_creation_tokens) == (512, 1024)


def test_extract_cache_tokens_anthropic_responses_nested_creation():
    """Responses-API shape carries the nested creation counter under
    ``input_tokens_details`` — same fallback, different container key.
    """
    usage = SimpleNamespace(
        input_tokens=900,
        output_tokens=200,
        input_tokens_details=SimpleNamespace(
            cached_tokens=300,
            cache_creation_tokens=600,
        ),
    )
    cache_usage = _extract_cache_tokens(usage)
    assert (cache_usage.cache_read_tokens, cache_usage.cache_creation_tokens) == (300, 600)


# ---------------------------------------------------------------------------
# Integration: create_chat_completion forwards tool caching + metrics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_chat_completion_tags_last_tool_for_anthropic():
    """End-to-end: non-stream create_chat_completion with Anthropic + tools
    stamps cache_control on the last tool in the list forwarded to
    litellm.acompletion, extracts cache-token usage, and records it on the
    execution context via custom metrics.
    """
    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "anthropic/claude-sonnet-4-5-20250929"
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.Semaphore(1)

    tools = [_openai_tool("alpha"), _openai_tool("beta"), _openai_tool("gamma")]
    messages = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "ping"},
    ]

    # Usage payload with Anthropic-style flat cache counters.
    fake_usage = SimpleNamespace(
        prompt_tokens=1200,
        completion_tokens=40,
        cache_read_input_tokens=1000,
        cache_creation_input_tokens=50,
    )
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="pong", tool_calls=None))],
        usage=fake_usage,
    )

    context = ExecutionContext(call_id="call_int_test", conversation_id="conv_int_test")

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="anthropic/claude-sonnet-4-5-20250929")),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    params={},
                    billing_scope_id="billing-scope-test",
                    credential_version_id="credential-version-test",
                    billing_scope_kind="platform",
                    pricing_authorization="standard_list",
                )
            ),
        ),
        patch(
            "framework.llm.litellm_service.admit_llm_request",
            new=AsyncMock(return_value=SimpleNamespace(has_reservations=False)),
        ),
        patch(
            "framework.llm.litellm_service.get_model_context_window",
            return_value=200000,
        ),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await svc.create_chat_completion(
            messages=messages,
            model="anthropic/claude-sonnet-4-5-20250929",
            temperature=1.0,
            stream=False,
            tools=tools,
            context=context,
            tenant_id="tenant-x",
        )

    # Verify litellm.acompletion was called with the tool list carrying
    # cache_control on the LAST tool only.
    call_kwargs = mock_litellm.acompletion.call_args.kwargs
    forwarded_tools = call_kwargs.get("tools")
    assert forwarded_tools is not None
    assert len(forwarded_tools) == 3
    assert "cache_control" not in forwarded_tools[0]
    assert "cache_control" not in forwarded_tools[1]
    assert forwarded_tools[2]["cache_control"] == {"type": "ephemeral"}
    # Original caller list is unmodified.
    assert "cache_control" not in tools[2]

    # Verify cache-token metrics landed on the context's custom metrics.
    assert context.custom_metrics["primary_cache_read_tokens"] == 1000
    assert context.custom_metrics["primary_cache_creation_tokens"] == 50
    assert context.custom_metrics["primary_input_tokens"] == 1200
    assert context.custom_metrics["primary_output_tokens"] == 40


@pytest.mark.asyncio
async def test_create_chat_completion_zero_cache_tokens_for_openai_no_hit():
    """Non-stream OpenAI completion with no cache hit records zero cache-read
    tokens (cache miss is still a valid signal to graph).
    """
    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.Semaphore(1)

    fake_usage = SimpleNamespace(
        prompt_tokens=500,
        completion_tokens=100,
        # No prompt_tokens_details / cached_tokens → cache miss (turn 1).
    )
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="answer", tool_calls=None))],
        usage=fake_usage,
    )

    context = ExecutionContext(call_id="call_no_cache", conversation_id="conv_no_cache")

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    params={},
                    billing_scope_id="billing-scope-test",
                    credential_version_id="credential-version-test",
                    billing_scope_kind="platform",
                    pricing_authorization="standard_list",
                )
            ),
        ),
        patch(
            "framework.llm.litellm_service.admit_llm_request",
            new=AsyncMock(return_value=SimpleNamespace(has_reservations=False)),
        ),
        patch("framework.llm.litellm_service.get_model_context_window", return_value=128000),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
            context=context,
            tenant_id="tenant-x",
        )

    assert context.custom_metrics["primary_cache_read_tokens"] == 0
    assert context.custom_metrics["primary_cache_creation_tokens"] == 0
