from __future__ import annotations

import asyncio
from types import SimpleNamespace

from agentflow.conversations import AsyncConversation
from agentflow.events import FinalResponse, ReasoningDelta, TextDelta, parse_event
from agentflow.models import ConversationInfo, Message
from agentflow.resources.conversations import AsyncConversationsResource
from agentflow.runs import RunOptions


class _FakeTransport:
    def __init__(self) -> None:
        self.json_body: dict | None = None

    async def stream_sse(self, _method: str, _path: str, *, json_body: dict):
        self.json_body = json_body
        yield {
            "type": "end",
            "call_id": "root",
            "content": {"result": "ok"},
            "timestamp": "2026-04-26T12:00:00+00:00",
            "seq": 1,
            "metadata": {},
        }


def test_parse_event_projects_reasoning_delta_separately() -> None:
    event = parse_event(
        {
            "type": "delta",
            "call_id": "root",
            "content": "Simple math problem.",
            "timestamp": "2026-04-26T12:00:00+00:00",
            "seq": 1,
            "metadata": {
                "content_type": "reasoning",
                "reasoning_item_id": "rs_123",
                "reasoning_summary_index": 0,
            },
        }
    )

    assert isinstance(event, ReasoningDelta)
    assert event.text == "Simple math problem."
    assert event.reasoning_item_id == "rs_123"
    assert event.reasoning_summary_index == 0
    assert event.seq == 1


def test_parse_event_keeps_visible_delta_as_text_delta() -> None:
    event = parse_event(
        {
            "type": "delta",
            "call_id": "root",
            "content": "Four.",
            "timestamp": "2026-04-26T12:00:00+00:00",
            "seq": 2,
            "metadata": {"content_type": "text"},
        }
    )

    assert isinstance(event, TextDelta)
    assert event.text == "Four."
    assert event.seq == 2


def test_run_options_translate_sdk_names_to_chat_request_names() -> None:
    payload = RunOptions(
        knowledge_base_ids=["kb_1"],
        sfdc_context_ids=[{"system": "crm", "type": "account", "id": "001"}],
        model_override="openai/gpt-5.4-mini",
    ).to_chat_payload("hello")

    assert payload["knowledge_bases"] == ["kb_1"]
    assert payload["context_refs"] == [{"system": "crm", "type": "account", "id": "001"}]
    assert payload["model"] == "openai/gpt-5.4-mini"
    assert "knowledge_base_ids" not in payload
    assert "sfdc_context_ids" not in payload
    assert "model_override" not in payload


def test_conversation_models_accept_conversation_id_alias() -> None:
    info = ConversationInfo.model_validate({"conversation_id": "conv_123", "agent_id": "agent_123"})
    message = Message.model_validate({"message_id": "msg_123", "role": "user", "content": "hello"})

    assert info.id == "conv_123"
    assert message.id == "msg_123"


def test_conversations_create_uses_client_side_conversation_id() -> None:
    resource = AsyncConversationsResource(None, client=SimpleNamespace(_transport=None))

    async def _run() -> None:
        conversation = await resource.create(agent="agent_123", conversation_id="conv_123")
        assert conversation.id == "conv_123"
        assert conversation.agent_id == "agent_123"

    asyncio.run(_run())


def test_run_drops_legacy_history_extra_before_chat_request() -> None:
    async def _run() -> None:
        transport = _FakeTransport()
        conversation = AsyncConversation(
            client=SimpleNamespace(defaults=None, _transport=transport),
            agent_id="agent_123",
            info=ConversationInfo(id="conv_123"),
        )

        await conversation.send(
            "next question",
            message_id="msg_123",
            options=RunOptions(
                extra={
                    "conversation_history": [{"role": "user", "content": "old local history"}],
                    "reset_conversation_history": True,
                }
            ),
        )

        assert transport.json_body is not None
        assert "conversation_history" not in transport.json_body
        assert "reset_conversation_history" not in transport.json_body

    asyncio.run(_run())


def test_collect_keeps_reasoning_out_of_visible_text_but_preserves_ordered_events() -> None:
    conversation = AsyncConversation(
        client=SimpleNamespace(defaults=None, _transport=None),
        agent_id="agent_123",
        info=ConversationInfo(id="conv_123"),
    )

    events = [
        ReasoningDelta(call_id="root", seq=1, text="Simple math problem."),
        TextDelta(call_id="root", seq=2, text="Four."),
        FinalResponse(
            call_id="root",
            seq=3,
            text="Four.",
            result="Four.",
            reasoning_summary="Simple math problem.",
            metrics={"reasoning_summary": "Simple math problem."},
        ),
    ]

    result = conversation._collect(events, None)

    assert result.text == "Four."
    assert result.final_response == "Four."
    assert result.reasoning_summary == "Simple math problem."
    assert [event.type for event in result.events] == ["reasoning_delta", "text_delta", "final_response"]


def test_collect_prefers_final_reasoning_summary_over_streamed_chunks() -> None:
    conversation = AsyncConversation(
        client=SimpleNamespace(defaults=None, _transport=None),
        agent_id="agent_123",
        info=ConversationInfo(id="conv_123"),
    )

    events = [
        ReasoningDelta(call_id="root", seq=1, text="First thought."),
        TextDelta(call_id="root", seq=2, text="Answer."),
        ReasoningDelta(call_id="root", seq=3, text="Second thought."),
        FinalResponse(
            call_id="root",
            seq=4,
            text="Answer.",
            result="Answer.",
            reasoning_summary="First thought.Second thought.",
        ),
    ]

    result = conversation._collect(events, None)

    assert result.text == "Answer."
    assert result.reasoning_summary == "First thought.Second thought."


def test_collect_joins_streamed_reasoning_chunks_without_extra_separators() -> None:
    conversation = AsyncConversation(
        client=SimpleNamespace(defaults=None, _transport=None),
        agent_id="agent_123",
        info=ConversationInfo(id="conv_123"),
    )

    events = [
        ReasoningDelta(call_id="root", seq=1, text="Think"),
        ReasoningDelta(call_id="root", seq=2, text="ing"),
        TextDelta(call_id="root", seq=3, text="Answer."),
        FinalResponse(call_id="root", seq=4, text="Answer.", result="Answer.", metrics={}),
    ]

    result = conversation._collect(events, None)

    assert result.text == "Answer."
    assert result.reasoning_summary == "Thinking"


def test_collect_falls_back_to_sub_agent_reasoning_when_root_has_none() -> None:
    """When the root delegated all reasoning to a sub-agent and the server
    didn't aggregate a summary, surface the sub-agent's reasoning rather
    than silently dropping it."""
    conversation = AsyncConversation(
        client=SimpleNamespace(defaults=None, _transport=None),
        agent_id="agent_123",
        info=ConversationInfo(id="conv_123"),
    )

    events = [
        ReasoningDelta(call_id="sub", parent_call_id="root", root_call_id="root", seq=1, text="Sub-agent reasoning."),
        TextDelta(call_id="root", root_call_id="root", seq=2, text="Done."),
        FinalResponse(call_id="root", root_call_id="root", seq=3, text="Done.", result="Done.", metrics={}),
    ]

    result = conversation._collect(events, None)

    assert result.text == "Done."
    assert result.reasoning_summary == "Sub-agent reasoning."
    assert [event.type for event in result.events] == ["reasoning_delta", "text_delta", "final_response"]


def test_collect_prefers_root_reasoning_over_sub_agent_in_fallback() -> None:
    """When both root and sub-agent reasoning streamed and the server didn't
    aggregate a summary, the root agent's reasoning wins — sub-agent
    reasoning is the secondary fallback, not a peer."""
    conversation = AsyncConversation(
        client=SimpleNamespace(defaults=None, _transport=None),
        agent_id="agent_123",
        info=ConversationInfo(id="conv_123"),
    )

    events = [
        ReasoningDelta(call_id="sub", parent_call_id="root", root_call_id="root", seq=1, text="Sub thought."),
        ReasoningDelta(call_id="root", root_call_id="root", seq=2, text="Root thought."),
        TextDelta(call_id="root", root_call_id="root", seq=3, text="Done."),
        FinalResponse(call_id="root", root_call_id="root", seq=4, text="Done.", result="Done.", metrics={}),
    ]

    result = conversation._collect(events, None)

    assert result.reasoning_summary == "Root thought."


def test_collect_prefers_aggregated_summary_over_sub_agent_fallback() -> None:
    """The server-aggregated ``FinalResponse.reasoning_summary`` always
    outranks the streamed-chunk fallback (root or sub-agent)."""
    conversation = AsyncConversation(
        client=SimpleNamespace(defaults=None, _transport=None),
        agent_id="agent_123",
        info=ConversationInfo(id="conv_123"),
    )

    events = [
        ReasoningDelta(call_id="sub", parent_call_id="root", root_call_id="root", seq=1, text="Sub thought."),
        TextDelta(call_id="root", root_call_id="root", seq=2, text="Done."),
        FinalResponse(
            call_id="root",
            root_call_id="root",
            seq=3,
            text="Done.",
            result="Done.",
            reasoning_summary="Aggregated summary.",
            metrics={},
        ),
    ]

    result = conversation._collect(events, None)

    assert result.reasoning_summary == "Aggregated summary."


def test_run_does_not_send_local_history_back_to_chat_endpoint() -> None:
    async def _run() -> None:
        transport = _FakeTransport()
        conversation = AsyncConversation(
            client=SimpleNamespace(defaults=None, _transport=transport),
            agent_id="agent_123",
            info=ConversationInfo(id="conv_123"),
            messages=[
                Message.model_validate({"id": "prior", "role": "assistant", "content": "previous answer"}),
            ],
        )

        events = [event async for event in conversation._run("next question", message_id="msg_123", options=None)]

        assert transport.json_body is not None
        assert transport.json_body["conversation_id"] == "conv_123"
        assert transport.json_body["message_id"] == "msg_123"
        assert "conversation_history" not in transport.json_body
        assert [event.type for event in events] == ["final_response"]
        assert [message.id for message in conversation.messages] == ["prior", "msg_123", "root"]

    asyncio.run(_run())
