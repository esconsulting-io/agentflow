import ast
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError
import pytest

from framework.services.system_events import (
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
from tests.utils.source_index import repository_python_trees

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SYSTEM_EVENT_PIPELINE_ALLOWLIST = {
    Path("app/endpoints/agent_lab.py"),
    Path("framework/prompts/system_context.py"),
    Path("framework/services/system_events.py"),
}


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
        "chat_configuration_changed",
        "goal_completed",
        "history_compaction",
        "user_cancellation",
        "wiki_update",
    }


def test_customer_timeline_producers_cannot_bypass_the_canonical_pipeline() -> None:
    bypasses: list[str] = []
    scanned_roots = (_REPO_ROOT / "app", _REPO_ROOT / "framework")
    for path, tree in repository_python_trees(_REPO_ROOT):
        if not any(path.is_relative_to(source_root) for source_root in scanned_roots):
            continue
        relative_path = path.relative_to(_REPO_ROOT)
        if relative_path in _SYSTEM_EVENT_PIPELINE_ALLOWLIST:
            continue
        if any(
            isinstance(node, ast.Call)
            and (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "add_system_event_part")
                or (isinstance(node.func, ast.Name) and node.func.id == "system_event_block")
            )
            for node in ast.walk(tree)
        ):
            bypasses.append(str(relative_path))

    assert bypasses == []
