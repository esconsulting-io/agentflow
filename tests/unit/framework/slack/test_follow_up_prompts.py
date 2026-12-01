from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from framework.llm.helper_models import AgentFlowLLMHelper
from framework.observability.usage_context import LLMUsageContext
from framework.services import follow_up_suggestions
from framework.services.follow_up_suggestions import parse_follow_up_suggestions
from framework.slack import follow_up_prompts
from framework.slack.events import normalize_slack_event
from framework.slack.follow_up_prompts import (
    build_slack_follow_up_messages,
    follow_up_suggestion_to_slack_prompt,
    generate_slack_follow_up_prompts,
)


@pytest.fixture
def helper_model_resolver(monkeypatch):
    resolver = AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-mini"))
    monkeypatch.setattr(
        follow_up_suggestions,
        "get_tenant_llm_service",
        lambda: SimpleNamespace(resolve_helper_model=resolver),
    )
    return resolver


def _message_turn():
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "Current user request",
                "ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None
    return turn


def test_parse_follow_up_suggestions_accepts_spa_contract() -> None:
    raw = json.dumps(
        {
            "should_suggest": True,
            "suggestions": [
                {"text": "**draft** a reply to Sarah?", "sources": ["email"]},
                {"text": "What changed in the **Slack thread**?", "sources": ["slack", "follow_up"]},
            ],
        }
    )

    assert parse_follow_up_suggestions(raw) == [
        {"text": "**draft** a reply to Sarah?", "sources": ["email"]},
        {"text": "What changed in the **Slack thread**?", "sources": ["slack", "follow_up"]},
    ]


def test_parse_follow_up_suggestions_returns_empty_when_model_declines() -> None:
    raw = json.dumps({"should_suggest": False, "suggestions": [{"text": "ignored", "sources": ["follow_up"]}]})

    assert parse_follow_up_suggestions(raw) == []


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps({"should_suggest": True, "suggestions": [{}, {}, {}, {}]}),
        json.dumps({"should_suggest": True, "suggestions": [{"text": "bad", "sources": ["unknown"]}]}),
        json.dumps({"should_suggest": True, "suggestions": [{"text": "bad", "sources": []}]}),
        json.dumps({"should_suggest": True, "suggestions": [{"text": "", "sources": ["follow_up"]}]}),
    ],
)
def test_parse_follow_up_suggestions_rejects_invalid_contract(raw: str) -> None:
    with pytest.raises(ValueError, match="Invalid follow-up suggestions response"):
        parse_follow_up_suggestions(raw)


def test_follow_up_suggestion_to_slack_prompt_titles_generated_text() -> None:
    prompt = follow_up_suggestion_to_slack_prompt(
        {
            "text": "**draft** a reply to Sarah?",
            "sources": ["email"],
        }
    )

    assert prompt == {
        "title": "draft a reply to Sarah?",
        "message": "**draft** a reply to Sarah?",
    }


async def test_build_slack_follow_up_messages_uses_persisted_history_and_current_answer(monkeypatch) -> None:
    parts = [
        ConversationPartData(
            id="user-1", conversation_id="conv-slack", seq=0, part_type="user", content="Earlier question"
        ),
        ConversationPartData(
            id="answer-1",
            conversation_id="conv-slack",
            seq=1,
            part_type=AGENT_TEXT_PART_TYPE,
            call_id="root-1",
            content="Earlier answer",
        ),
        ConversationPartData(
            id="user-2", conversation_id="conv-slack", seq=2, part_type="user", content="Current user request"
        ),
    ]

    async def count_parts(conversation_id: str) -> int:
        assert conversation_id == "conv-slack"
        return len(parts)

    async def list_parts(conversation_id: str, *, limit: int, offset: int):
        assert conversation_id == "conv-slack"
        assert limit == 5
        return parts[offset : offset + limit], len(parts)

    monkeypatch.setattr(
        follow_up_prompts.ConversationService,
        "count_visible_root_message_parts",
        count_parts,
    )
    monkeypatch.setattr(
        follow_up_prompts.ConversationService,
        "list_conversation_message_parts",
        list_parts,
    )

    messages = await build_slack_follow_up_messages(
        conversation_id="conv-slack",
        turn=_message_turn(),
        assistant_text="Current answer",
    )

    assert messages == [
        {"role": "user", "content": "Earlier question"},
        {"role": "assistant", "content": "Earlier answer"},
        {"role": "user", "content": "Current user request"},
        {"role": "assistant", "content": "Current answer"},
    ]


async def test_generate_slack_follow_up_prompts_calls_llm_like_spa(
    monkeypatch,
    helper_model_resolver,
) -> None:
    class FakeLLMService:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def create_chat_completion(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "should_suggest": True,
                                    "suggestions": [
                                        {"text": "**draft** a reply to Sarah?", "sources": ["email"]},
                                    ],
                                }
                            )
                        )
                    )
                ]
            )

    llm_service = FakeLLMService()
    monkeypatch.setattr(follow_up_suggestions.ServiceRegistry, "get", lambda _name: llm_service)

    prompts = await generate_slack_follow_up_prompts(
        tenant_id="tenant-a",
        agent_id="agent-db-main",
        conversation_id="conv-slack",
        messages=[
            {"role": "user", "content": "Summarize this account"},
            {"role": "assistant", "content": "Sarah owns the next step."},
        ],
    )

    assert prompts == [
        {
            "title": "draft a reply to Sarah?",
            "message": "**draft** a reply to Sarah?",
        }
    ]
    assert len(llm_service.calls) == 1
    call = llm_service.calls[0]
    helper_model_resolver.assert_awaited_once_with(
        "tenant-a",
        AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS,
        principal=None,
    )
    assert call["model"] == "openai/gpt-5.4-mini"
    assert call["stream"] is False
    assert call["response_format"] == {"type": "json_object"}
    assert call["max_tokens"] == 300
    assert call["temperature"] == 0.3
    assert call["tenant_id"] == "tenant-a"
    assert "model_" + "use_case" not in call
    assert isinstance(call["context"], LLMUsageContext)
    assert call["context"].agent_id == "agent-db-main"
    assert call["context"].conversation_id == "conv-slack"
    assert call["messages"][0]["content"] == follow_up_suggestions.FOLLOW_UP_PROMPT
    assert json.loads(call["messages"][1]["content"]) == [
        {"role": "user", "content": "Summarize this account"},
        {"role": "assistant", "content": "Sarah owns the next step."},
    ]


async def test_generate_slack_follow_up_prompts_returns_empty_on_invalid_llm_response(
    monkeypatch,
    helper_model_resolver,
) -> None:
    class FakeLLMService:
        async def create_chat_completion(self, **_kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "should_suggest": True,
                                    "suggestions": [{"text": "bad", "sources": ["not_allowed"]}],
                                }
                            )
                        )
                    )
                ]
            )

    monkeypatch.setattr(follow_up_suggestions.ServiceRegistry, "get", lambda _name: FakeLLMService())

    prompts = await generate_slack_follow_up_prompts(
        tenant_id="tenant-a",
        agent_id="agent-db-main",
        conversation_id="conv-slack",
        messages=[{"role": "assistant", "content": "Answer"}],
    )

    assert prompts == []
    helper_model_resolver.assert_awaited_once_with(
        "tenant-a",
        AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS,
        principal=None,
    )


async def test_generate_slack_follow_up_prompts_skips_provider_when_the_helper_is_off(monkeypatch) -> None:
    resolver = AsyncMock(return_value=None)
    monkeypatch.setattr(
        follow_up_suggestions,
        "get_tenant_llm_service",
        lambda: SimpleNamespace(resolve_helper_model=resolver),
    )
    monkeypatch.setattr(
        follow_up_suggestions.ServiceRegistry,
        "get",
        lambda _name: pytest.fail("provider service must not be acquired"),
    )

    prompts = await generate_slack_follow_up_prompts(
        tenant_id="tenant-a",
        agent_id="agent-db-main",
        conversation_id="conv-slack",
        messages=[{"role": "assistant", "content": "Answer"}],
    )

    assert prompts == []
    resolver.assert_awaited_once_with(
        "tenant-a",
        AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS,
        principal=None,
    )
