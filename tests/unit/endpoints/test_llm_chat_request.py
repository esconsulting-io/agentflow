from __future__ import annotations

from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.llm_chat_models import (
    AutocompleteRequest,
    ChatMessage,
    LLMChatRequest,
    LLMRecommendRequest,
)


@pytest.mark.parametrize(
    "payload",
    [
        {"role": "system", "content": "system context"},
        {"role": "developer", "content": "developer context"},
        {"role": "user", "content": "hello"},
        {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]},
        {"role": "assistant", "content": "hi"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "lookup_account", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "{}"},
        {"role": "function", "name": "legacy_lookup", "content": "{}"},
    ],
)
def test_chat_message_accepts_provider_valid_shapes(payload: dict[str, object]) -> None:
    ChatMessage.model_validate(payload)


@pytest.mark.parametrize(
    ("payload", "expected_message"),
    [
        ({"role": "system"}, "system messages must have content"),
        ({"role": "developer"}, "developer messages must have content"),
        ({"role": "user"}, "user messages must have content"),
        ({"role": "assistant"}, "assistant messages must have content or tool_calls"),
        ({"role": "assistant", "content": "hi", "tool_calls": []}, "assistant tool_calls must not be empty"),
        ({"role": "assistant", "tool_calls": [{}]}, "Field required"),
        (
            {"role": "assistant", "tool_calls": [{"id": "call_1", "type": "function", "function": {}}]},
            "Field required",
        ),
        (
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "lookup_account"},
                    }
                ],
            },
            "Field required",
        ),
        ({"role": "user", "content": [{"type": "text"}]}, "text content parts must include text"),
        ({"role": "user", "content": [{"type": "image_url"}]}, "image_url content parts must include image_url"),
        ({"role": "tool", "content": "{}"}, "tool messages must include tool_call_id"),
        ({"role": "function", "content": "{}"}, "function messages must include name"),
        (
            {"role": "user", "content": "hello", "tool_calls": []},
            "tool_calls are only valid on assistant messages",
        ),
        (
            {"role": "assistant", "content": "hi", "tool_call_id": "call_1"},
            "tool_call_id is only valid on tool messages",
        ),
    ],
)
def test_chat_message_rejects_provider_invalid_shapes(payload: dict[str, object], expected_message: str) -> None:
    with pytest.raises(ValidationError, match=expected_message):
        ChatMessage.model_validate(payload)


@pytest.mark.parametrize("helper", ["follow_up_suggestions", "welcome_intro"])
def test_llm_chat_request_accepts_agentflow_chat_helper(helper: str) -> None:
    request = LLMChatRequest.model_validate(
        {
            "messages": [{"role": "user", "content": "hello"}],
            "stream": False,
            "helper": helper,
        }
    )

    assert request.helper == helper


def test_llm_chat_request_keeps_reasoning_visibility_separate_from_reasoning_mode() -> None:
    request = LLMChatRequest.model_validate(
        {
            "messages": [{"role": "user", "content": "hello"}],
            "stream": False,
            "reasoning": {"mode": "enabled"},
            "include_reasoning": False,
        }
    )

    assert request.reasoning is not None
    assert request.include_reasoning is False


def test_llm_chat_request_rejects_non_boolean_reasoning_visibility() -> None:
    with pytest.raises(ValidationError, match="valid boolean"):
        LLMChatRequest.model_validate(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "stream": False,
                "include_reasoning": "false",
            }
        )


def test_llm_chat_request_rejects_unknown_helper() -> None:
    with pytest.raises(ValidationError, match="Input should be"):
        LLMChatRequest.model_validate(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "helper": "daily_overview",
                "stream": False,
            }
        )


def test_llm_chat_request_rejects_model_override_for_helper() -> None:
    with pytest.raises(ValidationError, match="model must be omitted"):
        LLMChatRequest.model_validate(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "model": "openai/gpt-5.4",
                "helper": "welcome_intro",
                "stream": False,
            }
        )


def test_autocomplete_request_rejects_caller_model() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AutocompleteRequest.model_validate(
            {
                "partial_prompt": "Draft the follow-up",
                "model": "openai/gpt-5.4",
            }
        )


def test_recommend_request_rejects_caller_model() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        LLMRecommendRequest.model_validate(
            {
                "user_input": "Pick one",
                "candidates": ["A", "B"],
                "model": "openai/gpt-5.4",
            }
        )
