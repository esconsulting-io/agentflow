from framework.llm.litellm_service import _normalize_messages_for_model


def test_normalizes_legacy_vision_parts_for_openai_gpt5():
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "whats this attachment"},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": "data:image/png;base64,AAA",
                        "detail": "auto",
                    },
                },
            ],
        }
    ]

    normalized = _normalize_messages_for_model(messages, "openai/gpt-5.4")
    parts = normalized[0]["content"]

    assert parts[0] == {"type": "input_text", "text": "whats this attachment"}
    assert parts[1] == {
        "type": "input_image",
        "image_url": "data:image/png;base64,AAA",
        "detail": "auto",
    }


def test_leaves_non_responses_models_unchanged():
    messages = [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]

    normalized = _normalize_messages_for_model(messages, "anthropic/claude-sonnet-4-5-20250929")

    assert normalized == messages


def test_normalizes_user_string_content_for_openai_gpt5():
    messages = [{"role": "user", "content": "hello from plain string"}]

    normalized = _normalize_messages_for_model(messages, "openai/gpt-5.4")

    assert normalized[0]["content"] == [{"type": "input_text", "text": "hello from plain string"}]
