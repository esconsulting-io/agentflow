import asyncio
from types import SimpleNamespace
import pytest


@pytest.mark.unit
@pytest.mark.asyncio
async def test_universal_role_normalization_and_tool_choice(monkeypatch):
    # Arrange
    from framework.llm.litellm_service import LiteLLMService

    captured_kwargs = {}

    async def fake_acompletion(**kwargs):
        nonlocal captured_kwargs
        captured_kwargs = kwargs
        # Return a minimal non-stream response
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )

    import litellm
    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    service = LiteLLMService(default_model="openai/gpt-4o-mini")

    # Case 1: No tools -> tool_choice should not be sent
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ]

    _ = await service.create_chat_completion(
        messages=messages,
        model="openai/gpt-4o-mini",
        temperature=0.1,
        stream=False,
        context=SimpleNamespace(add_llm_metrics=lambda *a, **k: None),
    )

    assert "tools" not in captured_kwargs
    assert "tool_choice" not in captured_kwargs

    # Case 2: With tools -> include tools, omit tool_choice by default
    tools = [
        {
            "type": "function",
            "function": {
                "name": "calculator",
                "description": "calc",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]

    _ = await service.create_chat_completion(
        messages=messages,
        model="openai/gpt-4o-mini",
        temperature=0.1,
        stream=False,
        tools=tools,
        context=SimpleNamespace(add_llm_metrics=lambda *a, **k: None),
    )

    assert "tools" in captured_kwargs and captured_kwargs["tools"]
    assert "tool_choice" not in captured_kwargs


@pytest.mark.unit
@pytest.mark.asyncio
async def test_universal_drop_name_on_non_user_roles(monkeypatch):
    # Arrange
    from framework.llm.litellm_service import LiteLLMService

    seen_messages = []

    async def fake_acompletion(**kwargs):
        nonlocal seen_messages
        seen_messages = kwargs.get("messages", [])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )

    import litellm
    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    service = LiteLLMService(default_model="openai/gpt-4o-mini")

    messages = [
        {"role": "system", "content": "sys", "name": "sys_name_should_be_dropped"},
        {"role": "assistant", "content": "asst", "name": "asst_name_should_be_dropped"},
        {"role": "user", "content": "hi", "name": "user_name_ok"},
    ]

    _ = await service.create_chat_completion(
        messages=messages,
        model="openai/gpt-4o-mini",
        temperature=0.1,
        stream=False,
        context=SimpleNamespace(add_llm_metrics=lambda *a, **k: None),
    )

    assert seen_messages[0]["role"] == "system" and "name" not in seen_messages[0]
    assert seen_messages[1]["role"] == "assistant" and "name" not in seen_messages[1]
    assert seen_messages[2]["role"] == "user" and seen_messages[2].get("name") == "user_name_ok"
