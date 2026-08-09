"""Unit tests for the unified ``actions`` dict: ``StateAction`` vs ``EventAction``.

Verifies that:
  - state-triggered actions land in ``ArtifactDefault.actions`` (the DB-facing
    flat dict) with the correct timestamp key,
  - event-triggered actions are registered to the in-memory
    ``_EVENT_ACTIONS`` / ``_EVENT_SCHEMAS`` / ``_EVENT_FOLLOW_UP_ACTIONS``
    tables, NOT into the DB dict,
  - content schemas are registered to ``_CONTENT_SCHEMAS``,
  - the decorator rejects malformed shapes loudly.
"""

from __future__ import annotations

from pydantic import BaseModel, ValidationError
import pytest

from framework.artifacts import (
    ArtifactBackendActionRoute,
    EventAction,
    StateAction,
    ToolAction,
    artifact,
    get_all_schemas,
    get_artifact_tool_action_config,
    get_content_schema,
    get_event_action_triggers_follow_up,
    get_event_actions,
    get_event_schema,
    get_state_schema,
)
from framework.artifacts.defaults import _DEFAULTS
from framework.artifacts.specs import (
    _CONTENT_SCHEMAS,
    _EVENT_ACTIONS,
    _EVENT_FOLLOW_UP_ACTIONS,
    _EVENT_SCHEMAS,
    _STATE_SCHEMAS,
    _TOOL_ACTIONS,
)
from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _backend_routes(*action_names: str) -> dict[str, ArtifactBackendActionRoute]:
    return {
        action_name: ArtifactBackendActionRoute(
            method="POST",
            path=f"/artifacts/{{artifact_id}}/test/{action_name}",
        )
        for action_name in action_names
    }


def _teardown(type_name: str) -> None:
    """Reset module-level registries so the next test starts clean."""
    _DEFAULTS.pop(type_name, None)
    _SUMMARIZERS.pop(type_name, None)
    _STRICT_TYPES.discard(type_name)
    _EVENT_ACTIONS.pop(type_name, None)
    _EVENT_FOLLOW_UP_ACTIONS.pop(type_name, None)
    _EVENT_SCHEMAS.pop(type_name, None)
    _CONTENT_SCHEMAS.pop(type_name, None)
    _STATE_SCHEMAS.pop(type_name, None)
    for key in tuple(_TOOL_ACTIONS):
        if key[0] == type_name:
            _TOOL_ACTIONS.pop(key)


def test_state_action_registers_into_defaults_actions_dict():
    type_name = "test_state_only"
    try:

        @artifact(
            description="Test fixture artifact.",
            artifact_type=type_name,
            label="Test",
            actions={"sent": StateAction(timestamp_key="sent_at")},
        )
        def summarize(content):
            return {"x": 1}

        default = _DEFAULTS[type_name]
        assert default.actions == {"sent": "sent_at"}
        assert get_event_actions(type_name) == frozenset()
    finally:
        _teardown(type_name)


def test_state_action_without_timestamp_is_none_in_defaults():
    type_name = "test_state_no_ts"
    try:

        @artifact(
            description="Test fixture artifact.",
            artifact_type=type_name,
            label="Test",
            actions={"deleted": StateAction()},
        )
        def summarize(content):
            return {"x": 1}

        assert _DEFAULTS[type_name].actions == {"deleted": None}
    finally:
        _teardown(type_name)


def test_event_action_skips_defaults_actions_dict():
    """EventActions must NOT land in the DB-facing flat dict — that's the
    state-diff path and would fire on accidental PATCH /state calls."""
    type_name = "test_event_only"
    try:

        @artifact(
            description="Test fixture artifact.",
            artifact_type=type_name,
            label="Test",
            actions={"row_updated": EventAction()},
        )
        def summarize(content):
            return {"x": 1}

        # DB-facing dict stays empty for event-only artifacts.
        assert _DEFAULTS[type_name].actions == {}
        # In-memory registry has the event name.
        assert get_event_actions(type_name) == frozenset({"row_updated"})
        assert get_event_action_triggers_follow_up(type_name, "row_updated") is False
    finally:
        _teardown(type_name)


def test_mixed_state_and_event_actions_split_correctly():
    type_name = "test_mixed"
    try:

        @artifact(
            description="Test fixture artifact.",
            artifact_type=type_name,
            label="Test",
            actions={
                "finalized": StateAction(timestamp_key="finalized_at"),
                "row_added": EventAction(),
                "row_removed": EventAction(),
            },
        )
        def summarize(content):
            return {"x": 1}

        assert _DEFAULTS[type_name].actions == {"finalized": "finalized_at"}
        assert get_event_actions(type_name) == frozenset({"row_added", "row_removed"})
    finally:
        _teardown(type_name)


def test_requires_review_registers_explicit_resolvers():
    type_name = "test_review_metadata"
    try:

        @artifact(
            description="Test fixture artifact.",
            artifact_type=type_name,
            label="Test",
            actions={"sent": StateAction(timestamp_key="sent_at")},
            requires_review=True,
            review_resolves_on=["sent"],
        )
        def summarize(content):
            return {"x": 1}

        default = _DEFAULTS[type_name]
        assert default.requires_review is True
        assert default.review_resolves_on == ("sent",)
    finally:
        _teardown(type_name)


def test_requires_review_accepts_event_action_resolvers():
    type_name = "test_review_event_metadata"
    try:

        @artifact(
            description="Test fixture artifact.",
            artifact_type=type_name,
            label="Test",
            actions={"row_created": EventAction()},
            requires_review=True,
            review_resolves_on=["row_created"],
        )
        def summarize(content):
            return {"x": 1}

        default = _DEFAULTS[type_name]
        assert default.requires_review is True
        assert default.review_resolves_on == ("row_created",)
        assert get_event_actions(type_name) == frozenset({"row_created"})
    finally:
        _teardown(type_name)


def test_event_action_summary_schema_registers():
    type_name = "test_event_with_schema"

    class RowUpdated(BaseModel):
        row_id: str
        new_value: str

    try:

        @artifact(
            description="Test fixture artifact.",
            artifact_type=type_name,
            label="Test",
            actions={"row_updated": EventAction(summary_schema=RowUpdated)},
        )
        def summarize(content):
            return {"x": 1}

        assert get_event_schema(type_name, "row_updated") is RowUpdated
    finally:
        _teardown(type_name)


def test_event_action_follow_up_metadata_registers():
    type_name = "test_event_follow_up"
    try:

        @artifact(
            description="Test fixture artifact.",
            artifact_type=type_name,
            label="Test",
            actions={
                "choice_selected": EventAction(triggers_follow_up=True),
                "field_changed": EventAction(),
            },
        )
        def summarize(content):
            return {"x": 1}

        assert get_event_action_triggers_follow_up(type_name, "choice_selected") is True
        assert get_event_action_triggers_follow_up(type_name, "field_changed") is False
        assert get_event_action_triggers_follow_up(type_name, "unknown") is False
    finally:
        _teardown(type_name)


def test_content_schema_registers():
    type_name = "test_content_schema"

    class MyContent(BaseModel):
        name: str

    try:

        @artifact(description="Test fixture artifact.", type=type_name, label="Test", content_schema=MyContent)
        def summarize(content):
            return {"x": 1}

        assert get_content_schema(type_name) is MyContent
    finally:
        _teardown(type_name)


def test_state_schema_and_backend_actions_register():
    type_name = "test_state_schema"

    class MyState(BaseModel):
        status: str = "draft"

    try:

        @artifact(
            description="Test fixture artifact.",
            type=type_name,
            label="Test",
            state_schema=MyState,
            backend_actions=("create", "delete"),
            backend_action_routes=_backend_routes("create", "delete"),
        )
        def summarize(content):
            return {"x": 1}

        assert get_state_schema(type_name) is MyState
        assert _DEFAULTS[type_name].backend_actions == ("create", "delete")
    finally:
        _teardown(type_name)


def test_tool_action_registers_generic_execution_contract():
    type_name = "test_tool_action"

    class MyContent(BaseModel):
        value: str

    try:

        @artifact(
            description="Test fixture artifact.",
            type=type_name,
            label="Test",
            content_schema=MyContent,
            actions={
                "completed": StateAction(timestamp_key="completed_at"),
                "discarded": StateAction(timestamp_key="discarded_at"),
            },
            backend_actions=("execute", "discard"),
            backend_action_routes=_backend_routes("execute", "discard"),
            tool_actions={
                "execute": ToolAction(
                    tool_names=("write_record", "verify_record"),
                    completed_state="completed",
                    in_progress_state="executing",
                )
            },
        )
        def summarize(content):
            return {"x": 1}

        config = get_artifact_tool_action_config(type_name, "execute")
        assert config is not None
        assert config.tool_names == ("write_record", "verify_record")
        assert config.completed_at_state == "completed_at"
        assert config.failed_at_state == "execute_failed_at"
        assert config.outcome_unknown_state == "execute_outcome_unknown"
        assert config.approval_source_state == "completed_approval_source"
    finally:
        _teardown(type_name)


def test_tool_action_must_reference_backend_and_state_actions():
    class MyContent(BaseModel):
        value: str

    with pytest.raises(ValueError, match="must also be declared in backend_actions"):

        @artifact(
            description="Test fixture artifact.",
            type="test_tool_action_missing_backend",
            label="Test",
            content_schema=MyContent,
            actions={
                "completed": StateAction(),
                "discarded": StateAction(),
            },
            tool_actions={
                "execute": ToolAction(
                    tool_names=("write_record",),
                    completed_state="completed",
                    in_progress_state="executing",
                )
            },
        )
        def summarize_missing_backend(content):
            return {"x": 1}

    with pytest.raises(ValueError, match="completed_state must also be declared as a StateAction"):

        @artifact(
            description="Test fixture artifact.",
            type="test_tool_action_missing_state",
            label="Test",
            content_schema=MyContent,
            actions={"discarded": StateAction()},
            backend_actions=("execute",),
            backend_action_routes=_backend_routes("execute"),
            tool_actions={
                "execute": ToolAction(
                    tool_names=("write_record",),
                    completed_state="completed",
                    in_progress_state="executing",
                )
            },
        )
        def summarize_missing_state(content):
            return {"x": 1}


def test_tool_action_requires_typed_content_and_unique_managed_state() -> None:
    with pytest.raises(ValueError, match="requires a content_schema"):

        @artifact(
            description="Test fixture artifact.",
            type="test_tool_action_missing_content_schema",
            label="Test",
            actions={"completed": StateAction(), "discarded": StateAction()},
            backend_actions=("execute",),
            backend_action_routes=_backend_routes("execute"),
            tool_actions={
                "execute": ToolAction(
                    tool_names=("write_record",),
                    completed_state="completed",
                    in_progress_state="executing",
                )
            },
        )
        def summarize_missing_content_schema(content):
            return {"x": 1}

    class MyContent(BaseModel):
        value: str

    with pytest.raises(ValueError, match="both manage state key"):

        @artifact(
            description="Test fixture artifact.",
            type="test_tool_action_state_collision",
            label="Test",
            content_schema=MyContent,
            actions={
                "completed": StateAction(),
                "discarded": StateAction(),
            },
            backend_actions=("execute", "retry"),
            backend_action_routes=_backend_routes("execute", "retry"),
            tool_actions={
                "execute": ToolAction(
                    tool_names=("write_record",),
                    completed_state="completed",
                    in_progress_state="executing",
                ),
                "retry": ToolAction(
                    tool_names=("write_record",),
                    completed_state="completed",
                    in_progress_state="retrying",
                ),
            },
        )
        def summarize_state_collision(content):
            return {"x": 1}

    with pytest.raises(ValueError, match="derives state key"):

        @artifact(
            description="Test fixture artifact.",
            type="test_tool_action_internal_state_collision",
            label="Test",
            content_schema=MyContent,
            actions={
                "completed": StateAction(),
                "discarded": StateAction(),
            },
            backend_actions=("execute",),
            backend_action_routes=_backend_routes("execute"),
            tool_actions={
                "execute": ToolAction(
                    tool_names=("write_record",),
                    completed_state="completed",
                    in_progress_state="completed",
                ),
            },
        )
        def summarize_internal_state_collision(content):
            return {"x": 1}


def test_tool_action_can_omit_discard_and_declares_lease_budget() -> None:
    type_name = "test_tool_action_without_discard"

    class MyContent(BaseModel):
        value: str

    try:

        @artifact(
            description="Test fixture artifact.",
            type=type_name,
            label="Test",
            content_schema=MyContent,
            actions={"completed": StateAction()},
            backend_actions=("execute",),
            backend_action_routes=_backend_routes("execute"),
            tool_actions={
                "execute": ToolAction(
                    tool_names=("write_record",),
                    completed_state="completed",
                    in_progress_state="executing",
                    discarded_state=None,
                    lease_timeout_seconds=1200,
                )
            },
        )
        def summarize(content):
            return {"x": 1}

        config = get_artifact_tool_action_config(type_name, "execute")
        assert config is not None
        assert config.discarded_state is None
        assert config.discarded_at_state is None
        assert config.lease_timeout_seconds == 1200
    finally:
        _teardown(type_name)


@pytest.mark.parametrize("artifact_type", ["1_report", "report-name"])
def test_artifact_type_must_be_a_valid_xml_tag(artifact_type: str):
    with pytest.raises(ValueError, match="XML tag name"):

        @artifact(description="Test fixture artifact.", type=artifact_type, label="Test")
        def summarize(content):
            return {"x": 1}


@pytest.mark.parametrize("backend_action", [" create", "create ", 1])
def test_backend_actions_are_validated_without_coercion(backend_action):
    with pytest.raises(ValueError, match="backend_actions"):

        @artifact(
            description="Test fixture artifact.",
            type="test_invalid_backend_action",
            label="Test",
            backend_actions=(backend_action,),
        )
        def summarize(content):
            return {"x": 1}


def test_backend_actions_reject_duplicates() -> None:
    with pytest.raises(ValueError, match="cannot contain duplicates"):

        @artifact(
            description="Test fixture artifact.",
            type="test_duplicate_backend_actions",
            label="Test",
            backend_actions=("create", "create"),
        )
        def summarize(content):
            return {"x": 1}


def test_get_all_schemas_aggregates_types_with_schemas():
    type_name_a = "test_schema_a"
    type_name_b = "test_schema_b"
    type_name_c = "test_schema_c"

    class ContentA(BaseModel):
        a: str

    class EventB(BaseModel):
        b: int

    class StateC(BaseModel):
        c: bool = False

    try:

        @artifact(description="Test fixture artifact.", type=type_name_a, label="A", content_schema=ContentA)
        def summarize_a(content):
            return {}

        @artifact(
            description="Test fixture artifact.",
            artifact_type=type_name_b,
            label="B",
            actions={"ev": EventAction(summary_schema=EventB)},
        )
        def summarize_b(content):
            return {}

        @artifact(description="Test fixture artifact.", artifact_type=type_name_c, label="C", state_schema=StateC)
        def summarize_c(content):
            return {}

        schemas = get_all_schemas()
        assert type_name_a in schemas
        assert "content" in schemas[type_name_a]
        assert schemas[type_name_a]["content"]["properties"]["a"]["type"] == "string"
        assert type_name_b in schemas
        assert "events" in schemas[type_name_b]
        assert "ev" in schemas[type_name_b]["events"]
        assert type_name_c in schemas
        assert "state" in schemas[type_name_c]
        assert schemas[type_name_c]["state"]["properties"]["c"]["type"] == "boolean"
    finally:
        _teardown(type_name_a)
        _teardown(type_name_b)
        _teardown(type_name_c)


def test_tasks_table_declares_event_summary_schemas():
    from framework.artifacts.defaults import load_artifact_defaults

    load_artifact_defaults()

    created_schema = get_event_schema("tasks_table", "task_created")
    updated_schema = get_event_schema("tasks_table", "task_updated")
    deleted_schema = get_event_schema("tasks_table", "task_deleted")

    assert created_schema is not None
    assert updated_schema is not None
    assert deleted_schema is not None

    created = created_schema.model_validate({"task_uuid": "t1", "task_name": "Follow up"})
    assert created.task_uuid == "t1"
    assert updated_schema.model_validate(
        {
            "task_uuid": "t1",
            "task_name": "Follow up",
            "fields_changed": ["priority"],
        }
    ).fields_changed == ["priority"]

    with pytest.raises(ValidationError):
        updated_schema.model_validate({"task_name": "Missing uuid"})


def test_recommendation_artifacts_declare_task_created_event_schema():
    from framework.artifacts.defaults import load_artifact_defaults

    load_artifact_defaults()

    schema = get_event_schema("account_recommendations", "task_created")

    assert "task_created" in get_event_actions("account_recommendations")
    assert schema is not None
    created = schema.model_validate(
        {
            "task_uuid": "task-1",
            "task_name": "Follow up",
            "recommendation_title": "Re-engage",
            "recommendation_type": "follow_up",
            "account_id": "acct-1",
            "account_name": "Acme",
        }
    )
    assert created.task_uuid == "task-1"

    with pytest.raises(ValidationError):
        schema.model_validate({"task_name": "Missing uuid"})

    assert "task_created" not in get_event_actions("account_summary")


def test_requires_review_requires_resolving_action():
    type_name = "test_review_missing_resolver"
    try:
        with pytest.raises(ValueError, match="requires_review=True requires at least one"):

            @artifact(
                description="Test fixture artifact.",
                artifact_type=type_name,
                label="Test",
                actions={"sent": StateAction()},
                requires_review=True,
            )
            def summarize(content):
                return {}
    finally:
        _teardown(type_name)


def test_review_resolver_must_be_declared_action():
    type_name = "test_review_bad_resolver"
    try:
        with pytest.raises(ValueError, match="must also be declared in actions"):

            @artifact(
                description="Test fixture artifact.",
                artifact_type=type_name,
                label="Test",
                actions={"sent": StateAction()},
                requires_review=True,
                review_resolves_on=["scheduled"],
            )
            def summarize(content):
                return {}
    finally:
        _teardown(type_name)


def test_rejects_non_spec_action_value():
    """``actions`` values must be a StateAction or EventAction; bare strings
    or ``None`` are caught loudly at decoration time instead of routing to
    the wrong trigger path at runtime."""
    type_name = "test_bad_shape"
    try:
        with pytest.raises(TypeError, match="StateAction.*EventAction"):

            @artifact(
                description="Test fixture artifact.",
                artifact_type=type_name,
                label="Test",
                actions={"sent": "sent_at"},
            )
            def summarize(content):
                return {}
    finally:
        _teardown(type_name)


def test_rejects_malformed_action_name():
    type_name = "test_bad_name"
    try:
        with pytest.raises(ValueError, match="actions\\['Bad Name'\\]"):

            @artifact(
                description="Test fixture artifact.",
                artifact_type=type_name,
                label="Test",
                actions={"Bad Name": StateAction()},
            )
            def summarize(content):
                return {}
    finally:
        _teardown(type_name)


def test_rejects_unknown_display_mode():
    type_name = "test_bad_display_mode"
    try:
        with pytest.raises(ValueError, match="display_mode must be one of"):

            @artifact(
                description="Test fixture artifact.",
                artifact_type=type_name,
                label="Test",
                display_mode="drawer",
            )
            def summarize(content):
                return {}
    finally:
        _teardown(type_name)
