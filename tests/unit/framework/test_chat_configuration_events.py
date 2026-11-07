from unittest.mock import AsyncMock

import pytest

from framework.llm.model_registry import ReasoningConfig
from framework.services import chat_configuration_events, system_events

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.asyncio
async def test_chat_configuration_event_uses_canonical_timeline_only_system_event(monkeypatch):
    add_system_event = AsyncMock()
    monkeypatch.setattr(
        system_events.ConversationService,
        "add_system_event_part",
        add_system_event,
    )

    await chat_configuration_events.write_model_chat_configuration_change_event(
        conversation_id="conv-1",
        message_id="msg-1",
        from_model_id="openai/gpt-5.4",
        to_model_id="openai/gpt-5.5",
        from_model_display="GPT-5.4",
        to_model_display="GPT-5.5",
        model_provider="openai",
        from_reasoning=ReasoningConfig(mode="effort", effort="low"),
        to_reasoning=ReasoningConfig(mode="effort", effort="low"),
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
        "system_event_version": 1,
        "chat_change_kind": "model",
        "chat_change_from_id": "openai/gpt-5.4",
        "chat_change_to_id": "openai/gpt-5.5",
        "chat_change_from": "GPT-5.4",
        "chat_change_to": "GPT-5.5",
        "chat_change_model_id": "openai/gpt-5.5",
        "chat_change_model_provider": "openai",
        "chat_change_reasoning_effort_from": "low",
        "chat_change_reasoning_effort_to": "low",
        "chat_change_reasoning_effort_from_display": "Low",
        "chat_change_reasoning_effort_to_display": "Low",
        "chat_change_reasoning_config_from": {"mode": "effort", "effort": "low", "reasoning_budget_tokens": None},
        "chat_change_reasoning_config_to": {"mode": "effort", "effort": "low", "reasoning_budget_tokens": None},
    }


@pytest.mark.asyncio
async def test_model_and_reasoning_effort_changes_share_one_timeline_event(monkeypatch):
    add_system_event = AsyncMock()
    monkeypatch.setattr(
        system_events.ConversationService,
        "add_system_event_part",
        add_system_event,
    )

    await chat_configuration_events.write_model_chat_configuration_change_event(
        conversation_id="conv-1",
        message_id="msg-1",
        from_model_id="openai/gpt-5.4",
        to_model_id="openai/gpt-5.5",
        from_model_display="GPT-5.4",
        to_model_display="GPT-5.5",
        model_provider="openai",
        from_reasoning=ReasoningConfig(mode="effort", effort="low"),
        to_reasoning=ReasoningConfig(mode="effort", effort="high"),
    )

    kwargs = add_system_event.await_args.kwargs
    assert kwargs["part_id"] == "ctx_chat_configuration_msg-1_model"
    assert kwargs["extra_metadata"]["trigger_display"] == (
        "Model changed from GPT-5.4 to GPT-5.5. Reasoning effort changed from Low to High."
    )
    assert (
        kwargs["extra_metadata"]
        | {
            "chat_change_reasoning_effort_from": "low",
            "chat_change_reasoning_effort_to": "high",
            "chat_change_reasoning_effort_from_display": "Low",
            "chat_change_reasoning_effort_to_display": "High",
            "chat_change_reasoning_config_from": {
                "mode": "effort",
                "effort": "low",
                "reasoning_budget_tokens": None,
            },
            "chat_change_reasoning_config_to": {
                "mode": "effort",
                "effort": "high",
                "reasoning_budget_tokens": None,
            },
        }
        == kwargs["extra_metadata"]
    )
    assert kwargs["extra_metadata"]["show_in_history"] is False


@pytest.mark.asyncio
async def test_reasoning_effort_only_change_is_timeline_only_and_uses_model_icon(monkeypatch):
    add_system_event = AsyncMock()
    monkeypatch.setattr(
        system_events.ConversationService,
        "add_system_event_part",
        add_system_event,
    )

    await chat_configuration_events.write_model_chat_configuration_change_event(
        conversation_id="conv-1",
        message_id="msg-1",
        from_model_id="openai/gpt-5.5",
        to_model_id="openai/gpt-5.5",
        from_model_display="GPT-5.5",
        to_model_display="GPT-5.5",
        model_provider="openai",
        from_reasoning=ReasoningConfig(mode="effort", effort="low"),
        to_reasoning=ReasoningConfig(mode="effort", effort="xhigh"),
    )

    kwargs = add_system_event.await_args.kwargs
    assert kwargs["part_id"] == "ctx_chat_configuration_msg-1_model"
    assert kwargs["extra_metadata"] == {
        "trigger_type": "chat_configuration_changed",
        "trigger_display": "Reasoning effort changed from Low to Extra High.",
        "show_in_timeline": True,
        "show_in_history": False,
        "system_event_version": 1,
        "chat_change_kind": "model",
        "chat_change_from_id": "openai/gpt-5.5",
        "chat_change_to_id": "openai/gpt-5.5",
        "chat_change_from": "GPT-5.5",
        "chat_change_to": "GPT-5.5",
        "chat_change_model_id": "openai/gpt-5.5",
        "chat_change_model_provider": "openai",
        "chat_change_reasoning_effort_from": "low",
        "chat_change_reasoning_effort_to": "xhigh",
        "chat_change_reasoning_effort_from_display": "Low",
        "chat_change_reasoning_effort_to_display": "Extra High",
        "chat_change_reasoning_config_from": {"mode": "effort", "effort": "low", "reasoning_budget_tokens": None},
        "chat_change_reasoning_config_to": {"mode": "effort", "effort": "xhigh", "reasoning_budget_tokens": None},
    }


@pytest.mark.asyncio
async def test_model_only_change_persists_omitted_reasoning_config(monkeypatch):
    add_system_event = AsyncMock()
    monkeypatch.setattr(
        system_events.ConversationService,
        "add_system_event_part",
        add_system_event,
    )

    await chat_configuration_events.write_model_chat_configuration_change_event(
        conversation_id="conv-1",
        message_id="msg-1",
        from_model_id="bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
        to_model_id="bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
        from_model_display="Claude Haiku",
        to_model_display="Claude Sonnet",
        from_reasoning=ReasoningConfig(mode="omitted"),
        to_reasoning=ReasoningConfig(mode="omitted"),
    )

    metadata = add_system_event.await_args.kwargs["extra_metadata"]
    assert metadata["chat_change_reasoning_config_from"] == {
        "mode": "omitted",
        "effort": None,
        "reasoning_budget_tokens": None,
    }
    assert metadata["chat_change_reasoning_config_to"] == metadata["chat_change_reasoning_config_from"]
    assert metadata["chat_change_reasoning_effort_from"] == "default"
    assert metadata["chat_change_reasoning_effort_to"] == "default"
