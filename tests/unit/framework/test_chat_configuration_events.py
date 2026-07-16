from unittest.mock import AsyncMock

import pytest

from framework.services import chat_configuration_events

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.asyncio
async def test_chat_configuration_event_uses_canonical_timeline_only_system_event(monkeypatch):
    add_system_event = AsyncMock()
    monkeypatch.setattr(
        chat_configuration_events.ConversationService,
        "add_system_event_part",
        add_system_event,
    )

    await chat_configuration_events.write_chat_configuration_change_event(
        conversation_id="conv-1",
        message_id="msg-1",
        kind="model",
        from_id="openai/gpt-5.4",
        to_id="openai/gpt-5.5",
        from_display="GPT-5.4",
        to_display="GPT-5.5",
        model_provider="openai",
    )

    kwargs = add_system_event.await_args.kwargs
    assert kwargs["conversation_id"] == "conv-1"
    assert kwargs["part_id"] == "ctx_chat_configuration_msg-1_model"
    assert "<chat_configuration_changed" in kwargs["content"]
    assert kwargs["extra_metadata"] == {
        "trigger_type": "chat_configuration_changed",
        "trigger_display": "Model changed from GPT-5.4 to GPT-5.5.",
        "show_in_timeline": True,
        "show_in_history": False,
        "chat_change_kind": "model",
        "chat_change_from_id": "openai/gpt-5.4",
        "chat_change_to_id": "openai/gpt-5.5",
        "chat_change_from": "GPT-5.4",
        "chat_change_to": "GPT-5.5",
        "chat_change_model_id": "openai/gpt-5.5",
        "chat_change_model_provider": "openai",
    }
