"""Supplied schedules must not lose events through date repair or ambiguous identity."""

import pytest

from framework.artifacts import Artifact
from framework.artifacts.custom_renderer import (
    CustomArtifactDefinition,
    validate_custom_artifact_component_data,
)
from framework.artifacts.specs import ArtifactContentValidationError
from framework.services.artifact_service import _validate_custom_content

pytestmark = [pytest.mark.unit, pytest.mark.fast]
SOURCE = (
    '@surface schedule catalog=basic\n@root\n<Calendar id="schedule" label="Launch schedule" '
    'rows="{{/events}}" date="2026-10-15" view="agenda" />'
)
EVENT = {
    "id": "review",
    "title": "Québec review",
    "start": "2026-10-15T09:00:00-04:00",
    "end": "2026-10-15T10:00:00-04:00",
    "description": "Line 1\n東京",
    "location": "Room, A",
}


def test_calendar_definition_preserves_offset_timestamps_and_exclusive_all_day_dates() -> None:
    events = [EVENT, {"id": "launch", "title": "Launch", "start": "2026-10-16", "end": "2026-10-18", "all_day": True}]
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": SOURCE, "catalog_id": "basic"}, "example_data": {"events": events}}
    )
    assert definition.example_data == {"events": events}
    validate_custom_artifact_component_data(SOURCE, {"events": events})
    validate_custom_artifact_component_data(SOURCE, {"events": []})


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"start": "2026-02-30T09:00:00Z"}, "valid ISO"),
        ({"start": "2026-10-15T09:00:00"}, "timezone offsets"),
        ({"start": "2026-10-15T24:00:00Z"}, "valid ISO"),
        ({"start": "2026-10-15T09:00:00+14:30"}, "timezone offsets"),
        ({"end": "2026-10-15T08:00:00-04:00"}, "after start"),
        ({"all_day": "true"}, "boolean"),
        ({"all_day": True, "start": "2026-02-30", "end": "2026-03-02"}, "valid calendar date"),
        ({"all_day": True, "start": "2026-10-15", "end": "2026-10-15"}, "after start"),
        ({"id": 5}, "nonempty string"),
        ({"tool": "create_meeting"}, "unsupported fields"),
    ],
)
def test_calendar_rejects_ambiguous_or_invalid_events(change: dict, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        validate_custom_artifact_component_data(SOURCE, {"events": [{**EVENT, **change}]})


@pytest.mark.parametrize(
    ("events", "error"),
    [([EVENT, EVENT], "identities must be unique"), ([{**EVENT, "id": str(i)} for i in range(201)], "more than 200")],
)
def test_calendar_rejects_duplicate_or_unbounded_events(events: list, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        validate_custom_artifact_component_data(SOURCE, {"events": events})


def test_calendar_rejects_children_unknown_view_and_invalid_anchor() -> None:
    for source, error in [
        (SOURCE.replace(" />", '><Text id="lost">Hidden</Text></Calendar>'), "cannot contain child"),
        (SOURCE.replace('view="agenda"', 'view="year"'), "Calendar.view"),
        (SOURCE.replace("2026-10-15", "2026-02-30"), "valid calendar date"),
    ]:
        with pytest.raises(ValueError, match=error):
            validate_custom_artifact_component_data(source, {"events": [EVENT]})


@pytest.mark.parametrize("empty_example", [False, True])
def test_saved_calendar_uses_explicit_event_contract_without_weakening_other_data(empty_example: bool) -> None:
    example = {"events": [] if empty_example else [EVENT], "caption": "Launch"}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": SOURCE, "catalog_id": "basic"}, "example_data": example}
    )
    runtime = {
        "events": [
            EVENT,
            {"id": "launch", "title": "Launch", "start": "2026-10-16", "end": "2026-10-18", "all_day": True},
        ],
        "caption": "Updated",
    }
    spec = Artifact(
        id="calendar-catalog",
        name="custom_calendar",
        description="Supplied calendar",
        label="Schedule",
        icon="calendar",
        body="",
        default_status="Draft",
        in_progress_status="",
        mdx_source=SOURCE,
        example_data=definition.example_data,
    )
    assert _validate_custom_content(spec, runtime) == runtime
    for content, message in [
        ({**runtime, "events": [{**EVENT, "tool": "create_meeting"}]}, "unsupported fields"),
        ({**runtime, "extra": True}, "keys must match"),
        ({**runtime, "caption": 3}, "must be a string"),
    ]:
        with pytest.raises(ArtifactContentValidationError) as rejected:
            _validate_custom_content(spec, content)
        assert message in rejected.value.errors[0]["msg"]
