"""Timeline icon choices survive saved content and reject unsupported glyph names."""

from pydantic import ValidationError
import pytest

from framework.artifacts.custom_renderer import validate_custom_artifact_component_data
from framework.artifacts.inline_visuals import TimelineContent
from framework.artifacts.timeline_icons import TIMELINE_ICON_KEYS

pytestmark = [pytest.mark.unit, pytest.mark.fast]
SOURCE = '@surface plan catalog=basic\n@root\n<Timeline id="events" label="Milestones" rows="{{/events}}" />'


def test_timeline_icons_round_trip_without_inventing_status_and_are_valid_for_a2mdx() -> None:
    icons = sorted(TIMELINE_ICON_KEYS)
    content = TimelineContent.model_validate({"items": [{"title": icon, "icon": icon} for icon in icons]})
    reloaded = TimelineContent.model_validate_json(content.model_dump_json())
    assert [item.icon for item in reloaded.items] == icons
    assert all(item.status is None for item in reloaded.items)
    validate_custom_artifact_component_data(
        SOURCE, {"events": [{"id": icon, "title": icon, "icon": icon} for icon in icons]}
    )
    omitted = TimelineContent.model_validate({"items": [{"title": "Unspecified"}]})
    assert omitted.items[0].icon is None
    assert omitted.items[0].status is None


@pytest.mark.parametrize("icon", ["invented-icon", " FLAG ", "check-circle", "🔴"])
def test_timeline_icon_names_are_exact_in_both_authoring_formats(icon: str) -> None:
    with pytest.raises(ValidationError) as native:
        TimelineContent.model_validate({"items": [{"title": "Release", "icon": icon}]})
    assert native.value.errors()[0]["loc"] == ("items", 0, "icon")
    assert native.value.errors()[0]["type"] == "literal_error"
    with pytest.raises(ValueError, match="Timeline row icon must be a supported timeline icon key"):
        validate_custom_artifact_component_data(
            SOURCE, {"events": [{"id": "release", "title": "Release", "icon": icon}]}
        )
