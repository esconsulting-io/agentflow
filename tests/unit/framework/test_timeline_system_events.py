from datetime import datetime, timezone

import pytest

from framework.database.base import ConversationPartData
from framework.services.timeline_service import TimelineBuilder

pytestmark = [pytest.mark.unit]


def _system_event_part(
    *,
    part_id: str,
    trigger_type: str,
    trigger_display: str,
    seq: int = 1,
    extra_metadata: dict[str, object] | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv_goal",
        part_type="system_event",
        seq=seq,
        content="<system_events>Goal completed</system_events>",
        started_at=datetime(2026, 6, 22, 12, 0, tzinfo=timezone.utc),
        extra_metadata={
            "trigger_type": trigger_type,
            "trigger_display": trigger_display,
            **(extra_metadata or {}),
        },
    )


def test_goal_completed_system_event_surfaces_as_chat_timeline_event() -> None:
    messages = TimelineBuilder(
        [
            _system_event_part(
                part_id="goal_completed_goal_1",
                trigger_type="goal_completed",
                trigger_display="Goal completed in 7 minutes",
                extra_metadata={
                    "system_event_version": 1,
                    "internal_action": {
                        "type": "open_conversation_goal",
                        "label": "Open goal",
                        "conversation_id": "conv_goal",
                    },
                },
            )
        ],
        metrics=[],
    ).build()

    assert messages == [
        {
            "type": "event",
            "id": "goal_completed_goal_1",
            "role": "event",
            "content": "Goal completed in 7 minutes",
            "timestamp": 1782129600000,
            "seq": 1,
            "metadata": {
                "trigger_type": "goal_completed",
                "trigger_display": "Goal completed in 7 minutes",
                "system_event_version": 1,
                "internal_action": {
                    "type": "open_conversation_goal",
                    "label": "Open goal",
                    "conversation_id": "conv_goal",
                },
            },
        }
    ]


def test_chat_configuration_system_event_preserves_renderer_metadata() -> None:
    messages = TimelineBuilder(
        [
            _system_event_part(
                part_id="ctx_chat_configuration_msg_1_model",
                trigger_type="chat_configuration_changed",
                trigger_display="Model changed from GPT-5.4 to GPT-5.5.",
                extra_metadata={
                    "show_in_history": False,
                    "chat_change_kind": "model",
                    "chat_change_from_id": "openai/gpt-5.4",
                    "chat_change_to_id": "openai/gpt-5.5",
                    "chat_change_from": "GPT-5.4",
                    "chat_change_to": "GPT-5.5",
                    "chat_change_model_id": "openai/gpt-5.5",
                    "chat_change_model_provider": "openai",
                },
            )
        ],
        metrics=[],
    ).build()

    assert messages[0]["content"] == "Model changed from GPT-5.4 to GPT-5.5."
    assert messages[0]["metadata"] == {
        "trigger_type": "chat_configuration_changed",
        "trigger_display": "Model changed from GPT-5.4 to GPT-5.5.",
        "chat_change_kind": "model",
        "chat_change_from_id": "openai/gpt-5.4",
        "chat_change_to_id": "openai/gpt-5.5",
        "chat_change_from": "GPT-5.4",
        "chat_change_to": "GPT-5.5",
        "chat_change_model_id": "openai/gpt-5.5",
        "chat_change_model_provider": "openai",
    }


@pytest.mark.parametrize("kind", ["root_agent", "model"])
@pytest.mark.parametrize("event_seq", [3, 65537])
@pytest.mark.parametrize("target_present", [True, False])
def test_chat_configuration_event_anchors_to_its_own_turn_across_exchanges(
    kind: str, event_seq: int, target_present: bool
) -> None:
    # Root switches persist before the new user row; model changes can persist
    # after its response. Neither may move the notice onto the previous turn.
    parts = [
        ConversationPartData(
            id="msg_previous", conversation_id="conv_goal", part_type="user", seq=1, content="Hi, how are you?"
        ),
        ConversationPartData(
            id="agent_previous",
            conversation_id="conv_goal",
            part_type="agent_text",
            seq=2,
            content="Doing well!",
            call_id="call_previous",
            root_call_id="call_previous",
        ),
        _system_event_part(
            part_id=f"ctx_chat_configuration_msg_target_{kind}",
            trigger_type="chat_configuration_changed",
            trigger_display="Configuration changed.",
            seq=event_seq,
            extra_metadata={"chat_change_kind": kind},
        ),
        ConversationPartData(
            id="msg_target", conversation_id="conv_goal", part_type="user", seq=4, content="Can you tell me a joke?"
        ),
        ConversationPartData(
            id="agent_target",
            conversation_id="conv_goal",
            part_type="agent_text",
            seq=5,
            content="A joke",
            call_id="call_target",
            root_call_id="call_target",
        ),
        ConversationPartData(
            id="msg_next", conversation_id="conv_goal", part_type="user", seq=131073, content="Thanks"
        ),
    ]

    if not target_present:
        # A switch may be persisted while preparation of its user row is still
        # in flight. An unrelated turn must never become its anchor.
        parts = [part for part in parts if part.id not in {"msg_target", "agent_target"}]

    messages = TimelineBuilder(parts, metrics=[]).build()

    assert [message["id"] for message in messages] == [
        "msg_previous",
        "agent_previous",
        f"ctx_chat_configuration_msg_target_{kind}",
        *(["msg_target", "agent_target"] if target_present else []),
        "msg_next",
    ]


def test_chat_configuration_system_events_keep_their_relative_order_before_turn() -> None:
    parts = [
        ConversationPartData(
            id="msg_1",
            conversation_id="conv_goal",
            part_type="user",
            seq=1,
            content="Hi",
            started_at=datetime(2026, 6, 22, 12, 0, tzinfo=timezone.utc),
        ),
        ConversationPartData(
            id="agent_1",
            conversation_id="conv_goal",
            part_type="agent_text",
            seq=2,
            content="Hello!",
            call_id="call_1",
            root_call_id="call_1",
            started_at=datetime(2026, 6, 22, 12, 0, 1, tzinfo=timezone.utc),
        ),
        _system_event_part(
            part_id="ctx_chat_configuration_msg_1_root_agent",
            trigger_type="chat_configuration_changed",
            trigger_display="Switched from Sales Agent to Contoso Agent",
            seq=65537,
            extra_metadata={"chat_change_kind": "root_agent"},
        ),
        _system_event_part(
            part_id="ctx_chat_configuration_msg_1_model",
            trigger_type="chat_configuration_changed",
            trigger_display="Model changed from GPT-5.5 to Claude Sonnet 4.5.",
            seq=65538,
            extra_metadata={"chat_change_kind": "model"},
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()

    assert [message["id"] for message in messages] == [
        "ctx_chat_configuration_msg_1_root_agent",
        "ctx_chat_configuration_msg_1_model",
        "msg_1",
        "agent_1",
    ]
