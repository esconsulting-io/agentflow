"""Unit tests for the unified ``actions`` dict: ``StateAction`` vs ``EventAction``.

Verifies that:
  - state-triggered actions land in ``ArtifactDefault.actions`` (the DB-facing
    flat dict) with the correct timestamp key,
  - event-triggered actions are registered to the in-memory
    ``_EVENT_ACTIONS`` / ``_EVENT_SCHEMAS`` tables, NOT into the DB dict,
  - content schemas are registered to ``_CONTENT_SCHEMAS``,
  - the decorator rejects malformed shapes loudly.
"""

from __future__ import annotations

from pydantic import BaseModel, ValidationError
import pytest

from framework.artifacts import (
    EventAction,
    StateAction,
    artifact,
    get_all_schemas,
    get_content_schema,
    get_event_actions,
    get_event_schema,
)
from framework.artifacts.defaults import _DEFAULTS
from framework.artifacts.specs import _CONTENT_SCHEMAS, _EVENT_ACTIONS, _EVENT_SCHEMAS
from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _teardown(type_name: str) -> None:
    """Reset module-level registries so the next test starts clean."""
    _DEFAULTS.pop(type_name, None)
    _SUMMARIZERS.pop(type_name, None)
    _STRICT_TYPES.discard(type_name)
    _EVENT_ACTIONS.pop(type_name, None)
    _EVENT_SCHEMAS.pop(type_name, None)
    _CONTENT_SCHEMAS.pop(type_name, None)


def test_state_action_registers_into_defaults_actions_dict():
    type_name = "test_state_only"
    try:

        @artifact(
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
    finally:
        _teardown(type_name)


def test_mixed_state_and_event_actions_split_correctly():
    type_name = "test_mixed"
    try:

        @artifact(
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
            artifact_type=type_name,
            label="Test",
            actions={"row_updated": EventAction(summary_schema=RowUpdated)},
        )
        def summarize(content):
            return {"x": 1}

        assert get_event_schema(type_name, "row_updated") is RowUpdated
    finally:
        _teardown(type_name)


def test_content_schema_registers():
    type_name = "test_content_schema"

    class MyContent(BaseModel):
        name: str

    try:

        @artifact(type=type_name, label="Test", content_schema=MyContent)
        def summarize(content):
            return {"x": 1}

        assert get_content_schema(type_name) is MyContent
    finally:
        _teardown(type_name)


def test_get_all_schemas_aggregates_types_with_schemas():
    type_name_a = "test_schema_a"
    type_name_b = "test_schema_b"

    class ContentA(BaseModel):
        a: str

    class EventB(BaseModel):
        b: int

    try:

        @artifact(type=type_name_a, label="A", content_schema=ContentA)
        def summarize_a(content):
            return {}

        @artifact(
            artifact_type=type_name_b,
            label="B",
            actions={"ev": EventAction(summary_schema=EventB)},
        )
        def summarize_b(content):
            return {}

        schemas = get_all_schemas()
        assert type_name_a in schemas
        assert "content" in schemas[type_name_a]
        assert schemas[type_name_a]["content"]["properties"]["a"]["type"] == "string"
        assert type_name_b in schemas
        assert "events" in schemas[type_name_b]
        assert "ev" in schemas[type_name_b]["events"]
    finally:
        _teardown(type_name_a)
        _teardown(type_name_b)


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

    for artifact_type in ("account_recommendations", "account_summary"):
        schema = get_event_schema(artifact_type, "task_created")

        assert "task_created" in get_event_actions(artifact_type)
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


def test_requires_review_requires_resolving_action():
    type_name = "test_review_missing_resolver"
    try:
        with pytest.raises(ValueError, match="requires_review=True requires at least one"):

            @artifact(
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
                artifact_type=type_name,
                label="Test",
                display_mode="drawer",
            )
            def summarize(content):
                return {}
    finally:
        _teardown(type_name)
