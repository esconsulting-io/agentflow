from __future__ import annotations

from pydantic import ValidationError
import pytest

from app.endpoints.llm import ChatMessage, LLMChatRequest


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


def test_llm_chat_request_accepts_known_observability_source() -> None:
    request = LLMChatRequest.model_validate(
        {
            "messages": [{"role": "user", "content": "hello"}],
            "stream": False,
            "source": "welcome_intro",
        }
    )

    assert request.source == "welcome_intro"


def test_llm_chat_request_rejects_unknown_observability_source() -> None:
    with pytest.raises(ValidationError, match="Input should be 'welcome_intro'"):
        LLMChatRequest.model_validate(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "stream": False,
                "source": "chat_input",
            }
        )
