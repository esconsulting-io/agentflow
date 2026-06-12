"""Unit tests for Anthropic ephemeral prompt-cache marker application.

These guard the per-turn LLM-input construction that makes multi-turn Claude
conversations pay ~10% cached-input-token cost on turn 2+.
"""

import pytest

from framework.llm.litellm_service import (
    _apply_anthropic_prompt_cache,
    _mark_content_parts_for_cache,
    _supports_anthropic_prompt_cache,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _short_ttl(monkeypatch):
    """Pin short-TTL marker so assertions on ``{"type": "ephemeral"}`` stay
    deterministic regardless of the project-wide default flipping.
    """
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "5m")
    yield


def test_supports_anthropic_prompt_cache_matches_provider_prefix():
    assert _supports_anthropic_prompt_cache("anthropic/claude-sonnet-4-5-20250929") is True
    assert _supports_anthropic_prompt_cache("anthropic/claude-haiku-4-5-20251001") is True


def test_supports_anthropic_prompt_cache_rejects_other_providers_and_non_strings():
    assert _supports_anthropic_prompt_cache("openai/gpt-5.4") is False
    assert _supports_anthropic_prompt_cache("xai/grok-4") is False
    assert _supports_anthropic_prompt_cache("gemini/gemini-2.5-pro") is False
    assert _supports_anthropic_prompt_cache(None) is False
    assert _supports_anthropic_prompt_cache(123) is False  # type: ignore[arg-type]


def test_supports_anthropic_prompt_cache_gates_bedrock_on_registry_data():
    assert _supports_anthropic_prompt_cache("bedrock/anthropic.claude-sonnet-4-20250514-v1:0") is True
    assert _supports_anthropic_prompt_cache("bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0") is True
    assert _supports_anthropic_prompt_cache("bedrock/anthropic.claude-3-5-haiku-20241022-v1:0") is True
    # AWS never took 3.5 Sonnet v2 prompt caching to GA; its registry spec
    # leaves supports_prompt_caching off.
    assert _supports_anthropic_prompt_cache("bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0") is False
    # Unregistered Bedrock models carry no AWS-side support evidence.
    assert _supports_anthropic_prompt_cache("bedrock/amazon.nova-pro-v1:0") is False


def test_supports_anthropic_prompt_cache_surfaces_registry_errors(monkeypatch):
    def fail_lookup(_model: str):
        raise RuntimeError("registry lookup failed")

    monkeypatch.setattr("framework.llm.litellm_service.get_model_spec", fail_lookup)

    with pytest.raises(RuntimeError, match="registry lookup failed"):
        _supports_anthropic_prompt_cache("bedrock/anthropic.claude-sonnet-4-20250514-v1:0")


def test_mark_content_parts_wraps_bare_string():
    marked = _mark_content_parts_for_cache("You are a helpful assistant.")
    assert marked == [
        {
            "type": "text",
            "text": "You are a helpful assistant.",
            "cache_control": {"type": "ephemeral"},
        }
    ]


def test_mark_content_parts_leaves_whitespace_only_string_unchanged():
    assert _mark_content_parts_for_cache("   ") == "   "
    assert _mark_content_parts_for_cache("") == ""


def test_mark_content_parts_tags_last_text_part_in_list():
    parts = [
        {"type": "text", "text": "first"},
        {"type": "text", "text": "second"},
    ]
    marked = _mark_content_parts_for_cache(parts)
    assert marked[0] == {"type": "text", "text": "first"}
    assert marked[1] == {
        "type": "text",
        "text": "second",
        "cache_control": {"type": "ephemeral"},
    }


def test_mark_content_parts_tags_input_text_for_responses_shape():
    parts = [{"type": "input_text", "text": "developer prompt"}]
    marked = _mark_content_parts_for_cache(parts)
    assert marked[0]["cache_control"] == {"type": "ephemeral"}


def test_mark_content_parts_leaves_non_text_single_part_unchanged():
    # An image-only or tool-result single part returns the original list ref.
    parts = [{"type": "image_url", "image_url": "data:image/png;base64,AAA"}]
    marked = _mark_content_parts_for_cache(parts)
    assert marked is parts


def test_apply_prompt_cache_is_noop_for_openai():
    messages = [{"role": "system", "content": "prompt"}]
    assert _apply_anthropic_prompt_cache(messages, "openai/gpt-5.4") is messages


def test_apply_prompt_cache_is_noop_for_empty_message_list():
    assert _apply_anthropic_prompt_cache([], "anthropic/claude-sonnet-4-5-20250929") == []


def test_apply_prompt_cache_tags_system_message_for_bedrock_claude():
    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Hello"},
    ]
    result = _apply_anthropic_prompt_cache(messages, "bedrock/anthropic.claude-sonnet-4-20250514-v1:0")
    assert result is not messages
    assert result[0]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_apply_prompt_cache_is_noop_for_uncacheable_bedrock_claude():
    messages = [{"role": "system", "content": "prompt"}]
    result = _apply_anthropic_prompt_cache(messages, "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0")
    assert result is messages


def test_apply_prompt_cache_tags_first_system_message_for_anthropic():
    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Hello"},
    ]
    result = _apply_anthropic_prompt_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    # Returns a new list so callers can compare by identity.
    assert result is not messages
    assert result[0] is not messages[0]
    assert result[1] is messages[1]  # untouched
    cached_parts = result[0]["content"]
    assert isinstance(cached_parts, list)
    assert cached_parts[0]["text"] == "You are a helpful assistant."
    assert cached_parts[0]["cache_control"] == {"type": "ephemeral"}


def test_apply_prompt_cache_tags_developer_role_for_responses_api():
    # The Responses API uses 'developer' instead of 'system'.
    items = [
        {"role": "developer", "content": "large system prompt"},
        {"role": "user", "content": [{"type": "input_text", "text": "Hi"}]},
    ]
    result = _apply_anthropic_prompt_cache(items, "anthropic/claude-sonnet-4-5-20250929")
    assert result[0]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_apply_prompt_cache_only_tags_first_system_message():
    messages = [
        {"role": "system", "content": "first"},
        {"role": "user", "content": "q"},
        {"role": "system", "content": "second"},
    ]
    result = _apply_anthropic_prompt_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    assert result[0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    # The later system message is not re-tagged.
    assert result[2]["content"] == "second"


def test_apply_prompt_cache_skips_when_no_system_message():
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]
    result = _apply_anthropic_prompt_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    # Messages untouched; result carries the same references.
    assert len(result) == 2
    assert result[0] is messages[0]
    assert result[1] is messages[1]


def test_apply_prompt_cache_preserves_existing_content_parts():
    messages = [
        {
            "role": "system",
            "content": [
                {"type": "text", "text": "part 1"},
                {"type": "text", "text": "part 2"},
            ],
        },
        {"role": "user", "content": "ask"},
    ]
    result = _apply_anthropic_prompt_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    parts = result[0]["content"]
    assert parts[0] == {"type": "text", "text": "part 1"}
    assert parts[1] == {
        "type": "text",
        "text": "part 2",
        "cache_control": {"type": "ephemeral"},
    }
