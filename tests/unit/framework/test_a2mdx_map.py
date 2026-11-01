"""Invalid coordinates or marker metadata must never create misleading maps."""

import pytest

from framework.artifacts import Artifact
from framework.artifacts.custom_renderer import CustomArtifactDefinition, validate_custom_artifact_component_data
from framework.artifacts.specs import ArtifactContentValidationError
from framework.services.artifact_service import _validate_custom_content

pytestmark = [pytest.mark.unit, pytest.mark.fast]
SOURCE = '@surface locations catalog=basic\n@root\n<Map id="map" title="Delivery locations" markers="{{/places}}" />'
POINT = {"lat": 45.5019, "lng": -73.5674, "label": "Café, Québec"}


@pytest.mark.parametrize("empty_example", [False, True])
def test_saved_map_preserves_exact_markers_with_optional_metadata_and_polar_coordinates(empty_example: bool) -> None:
    content = {"places": [POINT, {"id": "pole", "lat": 90, "lng": 180}]}
    example = {"places": []} if empty_example else content
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": SOURCE, "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    spec = Artifact(
        id="map-catalog",
        name="custom_map",
        description="Locations",
        label="Map",
        icon="map_pin",
        body="",
        default_status="Draft",
        in_progress_status="",
        mdx_source=definition.mdx.source,
        example_data=definition.example_data,
    )
    assert _validate_custom_content(spec, content) == content
    assert _validate_custom_content(spec, {"places": []}) == {"places": []}
    with pytest.raises(ArtifactContentValidationError) as rejected:
        _validate_custom_content(spec, {"places": [{**POINT, "href": "javascript:alert(1)"}]})
    assert "unsupported fields" in rejected.value.errors[0]["msg"]
    with pytest.raises(ArtifactContentValidationError) as rejected:
        _validate_custom_content(spec, {**content, "unknown": True})
    assert "keys must match" in rejected.value.errors[0]["msg"]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"lat": "45.5"}, "finite number"),
        ({"lat": True}, "finite number"),
        ({"lat": float("nan")}, "finite number"),
        ({"lng": float("inf")}, "finite number"),
        ({"lat": 90.01}, "coordinates require"),
        ({"lng": -180.01}, "coordinates require"),
        ({"label": " "}, "nonempty string"),
        ({"label": None}, "nonempty string"),
        ({"id": 5}, "nonempty string"),
        ({"onClick": "script"}, "unsupported fields"),
    ],
)
def test_map_rejects_invalid_marker_contracts(change: dict, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        validate_custom_artifact_component_data(SOURCE, {"places": [{**POINT, **change}]})


def test_map_rejects_duplicate_ids_unbounded_data_and_unrendered_children() -> None:
    for points, error in [([{**POINT, "id": "one"}] * 2, "ids must be unique"), ([POINT] * 201, "more than 200")]:
        with pytest.raises(ValueError, match=error):
            validate_custom_artifact_component_data(SOURCE, {"places": points})
    with pytest.raises(ValueError, match="cannot contain child"):
        validate_custom_artifact_component_data(
            SOURCE.replace(" />", '><Text id="lost">Lost</Text></Map>'), {"places": [POINT]}
        )


@pytest.mark.parametrize("basemap", ["overview", "light", "streets"])
def test_map_accepts_only_free_declared_basemaps(basemap: str) -> None:
    source = SOURCE.replace(" />", f' basemap="{basemap}" />')
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"places": [POINT]}}
    )
    assert definition.mdx.source == source
    validate_custom_artifact_component_data(source, {"places": [POINT, {"lat": 90, "lng": 0}]})


@pytest.mark.parametrize("basemap", ["paid", "https://tiles.example/style", "{{/style}}", "Light", ""])
def test_map_rejects_unknown_or_dynamic_basemaps(basemap: str) -> None:
    with pytest.raises(ValueError, match="Map.basemap must be overview, light, or streets"):
        validate_custom_artifact_component_data(
            SOURCE.replace(" />", f' basemap="{basemap}" />'), {"places": [POINT], "style": "light"}
        )
