from uuid import uuid4

from pydantic import ValidationError
import pytest

from agentflow_core.models.system_events import (
    SYSTEM_EVENT_REGISTRY,
    SYSTEM_EVENT_VERSION,
    OpenArtifactSystemEventAction,
    OpenConversationGoalSystemEventAction,
    OpenWikiPageSystemEventAction,
    SystemEventInternalActionType,
    SystemEventKind,
    build_system_event,
    project_system_event_timeline_metadata,
    validate_system_event_internal_action,
)


def test_registered_event_build_owns_visibility_version_and_internal_action() -> None:
    artifact_id = f"art_{uuid4().hex}"
    event = build_system_event(
        kind=SystemEventKind.ARTIFACT_ACTION,
        trigger_display="Email draft sent",
        body="The user sent the email draft.",
        attrs={"id": artifact_id, "type": "email_draft", "action": "sent"},
        metadata={"artifact_id": artifact_id},
        internal_action=OpenArtifactSystemEventAction(
            label="Open artifact",
            artifact_id=artifact_id,
            artifact_type="email_draft",
        ),
    )

    assert "<artifact_action" in event.content
    assert event.extra_metadata == {
        "artifact_id": artifact_id,
        "trigger_type": "artifact_action",
        "trigger_display": "Email draft sent",
        "show_in_timeline": True,
        "show_in_history": True,
        "system_event_version": SYSTEM_EVENT_VERSION,
        "internal_action": {
            "type": "open_artifact",
            "label": "Open artifact",
            "artifact_id": artifact_id,
            "artifact_type": "email_draft",
        },
    }


def test_registry_rejects_reserved_metadata_and_disallowed_internal_actions() -> None:
    with pytest.raises(ValueError, match="reserved system-event fields"):
        build_system_event(
            kind=SystemEventKind.WIKI_UPDATE,
            trigger_display="Updated Wiki page projects/acme.md",
            body="Updated Wiki page projects/acme.md",
            metadata={"show_in_history": False},
        )

    with pytest.raises(ValueError, match="open_conversation_goal is not allowed"):
        build_system_event(
            kind=SystemEventKind.WIKI_UPDATE,
            trigger_display="Updated Wiki page projects/acme.md",
            body="Updated Wiki page projects/acme.md",
            internal_action=OpenConversationGoalSystemEventAction(
                label="Open goal",
                conversation_id=f"conv_{uuid4().hex}",
            ),
        )


def test_internal_action_union_rejects_unknown_and_malformed_payloads() -> None:
    with pytest.raises(ValidationError):
        validate_system_event_internal_action(
            {
                "type": "open_dashboard",
                "label": "Open dashboard",
                "dashboard_id": str(uuid4()),
            }
        )

    with pytest.raises(ValidationError):
        validate_system_event_internal_action(
            {
                "type": "open_wiki_page",
                "label": "Open Wiki page",
                "path": " projects/acme.md ",
            }
        )


def test_timeline_projection_preserves_typed_internal_action_and_registered_fields() -> None:
    action = OpenWikiPageSystemEventAction(label="Open Wiki page", path="projects/acme.md")
    projection = project_system_event_timeline_metadata(
        {
            "trigger_type": "wiki_update",
            "trigger_display": "Updated Wiki page projects/acme.md",
            "system_event_version": SYSTEM_EVENT_VERSION,
            "internal_action": action.model_dump(mode="json"),
        }
    )

    assert projection.invalid_internal_action is False
    assert projection.invalid_required_fields == ()
    assert projection.metadata == {
        "trigger_type": "wiki_update",
        "trigger_display": "Updated Wiki page projects/acme.md",
        "system_event_version": SYSTEM_EVENT_VERSION,
        "internal_action": {
            "type": "open_wiki_page",
            "label": "Open Wiki page",
            "path": "projects/acme.md",
        },
    }


def test_timeline_projection_rejects_actions_not_owned_by_the_event_type() -> None:
    projection = project_system_event_timeline_metadata(
        {
            "trigger_type": "chat_configuration_changed",
            "trigger_display": "Model changed",
            "internal_action": {
                "type": "open_conversation_goal",
                "label": "Open goal",
                "conversation_id": f"conv_{uuid4().hex}",
            },
        }
    )

    assert projection.invalid_internal_action is True
    assert "internal_action" not in projection.metadata


def test_registry_declares_exact_internal_action_ownership() -> None:
    assert SYSTEM_EVENT_REGISTRY[SystemEventKind.ARTIFACT_ACTION].allowed_internal_actions == frozenset(
        {SystemEventInternalActionType.OPEN_ARTIFACT}
    )
    assert SYSTEM_EVENT_REGISTRY[SystemEventKind.GOAL_COMPLETED].allowed_internal_actions == frozenset(
        {SystemEventInternalActionType.OPEN_CONVERSATION_GOAL}
    )
    assert SYSTEM_EVENT_REGISTRY[SystemEventKind.WIKI_UPDATE].allowed_internal_actions == frozenset(
        {SystemEventInternalActionType.OPEN_WIKI_PAGE}
    )
    assert SYSTEM_EVENT_REGISTRY[SystemEventKind.CHAT_CONFIGURATION_CHANGED].allowed_internal_actions == frozenset()


def test_registered_trigger_vocabulary_is_explicit_for_spa_parity() -> None:
    """Keep the SPA presentation fixture aligned with the AgentFlow registry."""
    trigger_types = {definition.trigger_type.value for definition in SYSTEM_EVENT_REGISTRY.values()}

    assert trigger_types == {
        "artifact_action",
        "artifact_summary",
        "artifact_validation",
        "assigned_tool_unavailable",
        "chat_configuration_changed",
        "goal_completed",
        "goal_transition",
        "history_compaction",
        "integration_connected",
        "model_fallback",
        "model_setting_omitted",
        "question_answered",
        "user_cancellation",
        "wiki_update",
    }


def test_goal_events_split_history_from_the_customer_timeline() -> None:
    """Goal state is model history; the completion card is the customer timeline.

    Both used to be true of ``goal_completed``, which meant completing a goal
    replayed the completion twice — once as the card and once as the transition
    that carries the final state.
    """
    transition = SYSTEM_EVENT_REGISTRY[SystemEventKind.GOAL_TRANSITION]
    completed = SYSTEM_EVENT_REGISTRY[SystemEventKind.GOAL_COMPLETED]

    assert (transition.show_in_history, transition.show_in_timeline) == (True, False)
    assert (completed.show_in_history, completed.show_in_timeline) == (False, True)
    assert transition.block_name == "goal_transition"
