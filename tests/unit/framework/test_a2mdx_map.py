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
    with pytest.raises(ValueError, match="requires details on every marker"):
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


def test_map_details_validate_every_point_and_collect_nested_authorized_images() -> None:
    from framework.artifacts.custom_renderer import a2mdx_asset_references, validate_custom_artifact_runtime_data

    source = SOURCE.replace(
        " />",
        '><Column id="detail"><Image id="photo" file="{{/point.photo}}" alt="{{/point.alt}}" />'
        '<Text id="summary">{{/point.description}}</Text>'
        '<Link id="more" label="Details" href="{{/point.url}}" /></Column></Map>',
    )
    file_id = "ad2cdfea-52c1-4c08-9d4c-dbfb0b446a6c"
    details = {
        "photo": {"file_id": file_id},
        "alt": "Café, Québec",
        "description": "Supplied description",
        "url": "https://example.com/place",
    }
    content = {
        "places": [{**POINT, "details": details}, {**POINT, "details": {**details, "description": "Second location"}}]
    }
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": content}
    )
    validate_custom_artifact_runtime_data(definition.example_data, content, mdx_source=source)
    references = a2mdx_asset_references(source, content)
    assert [(ref.file_id, ref.path) for ref in references] == [
        (file_id, ("places", index, "details", "photo", "file_id")) for index in range(2)
    ]
    validate_custom_artifact_runtime_data(definition.example_data, {"places": []}, mdx_source=source)
    for invalid, message in [
        ({**details, "photo": {"file_id": "invalid"}}, "canonical UUID"),
        ({**details, "url": "javascript:alert(1)"}, "HTTPS"),
        ({key: value for key, value in details.items() if key != "description"}, "missing example data"),
    ]:
        with pytest.raises(ValueError, match=message):
            validate_custom_artifact_component_data(
                source, {"places": [{**POINT, "details": details}, {**POINT, "details": invalid}]}
            )


def test_map_details_cannot_nest_maps_or_escape_their_data_scope() -> None:
    with pytest.raises(ValueError, match="Map cannot be nested"):
        validate_custom_artifact_component_data(
            SOURCE.replace(" />", '><Map id="nested" markers="{{/places}}" /></Map>'),
            {"places": [POINT]},
        )
    with pytest.raises(ValueError, match="missing example data"):
        validate_custom_artifact_component_data(
            '@surface scoped\n@root\n<Text id="outside">{{/point.description}}</Text>',
            {"places": [{**POINT, "details": {"description": "Private point detail"}}]},
        )


def test_map_country_values_preserve_zero_missing_and_runtime_row_changes() -> None:
    from framework.artifacts.custom_renderer import validate_custom_artifact_runtime_data

    source = SOURCE.replace(" />", ' regions="{{/countries}}" region_label="Bookings" />')
    example = {"places": [], "countries": [{"country": "CAN", "value": 0}, {"country": "FRA", "value": None}]}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
    )
    revised = {"places": [], "countries": [{"country": "JPN", "value": 42}, {"country": "USA", "value": -5}]}
    validate_custom_artifact_runtime_data(definition.example_data, revised, mdx_source=source)
    assert definition.example_data == example
    validate_custom_artifact_runtime_data(definition.example_data, {"places": [], "countries": []}, mdx_source=source)


@pytest.mark.parametrize(
    ("regions", "message"),
    [
        ([{"country": "can", "value": 0}], "not supported"),
        ([{"country": "ZZZ", "value": 0}], "not supported"),
        ([{"country": "CAN", "value": "0"}], "finite number"),
        ([{"country": "CAN", "value": True}], "finite number"),
        ([{"country": "CAN", "value": float("inf")}], "finite number"),
        ([{"country": "CAN"}], "exactly country and value"),
        ([{"country": "CAN", "value": 0}] * 2, "IDs must be unique"),
    ],
)
def test_map_rejects_country_data_that_cannot_be_rendered(regions: list, message: str) -> None:
    source = SOURCE.replace(" />", ' regions="{{/countries}}" />')
    with pytest.raises(ValueError, match=message):
        validate_custom_artifact_component_data(source, {"places": [], "countries": regions})


@pytest.mark.parametrize(
    ("attributes", "point", "message"),
    [
        ('color_by="category"', POINT, "category"),
        ('color_by="value"', POINT, "finite number"),
        ('color_by="value"', {**POINT, "value": -1}, "nonnegative"),
        ('size_by="value"', POINT, "finite number"),
        ('size_by="value"', {**POINT, "value": -1}, "nonnegative"),
        ('color_by="category" size_by="value"', POINT, "not both"),
        ('color_by="label"', POINT, "must be category"),
        ('size_by="lat"', POINT, "must be value"),
    ],
)
def test_map_rejects_ambiguous_or_missing_point_encoding(attributes: str, point: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_custom_artifact_component_data(SOURCE.replace(" />", f" {attributes} />"), {"places": [point]})


def test_map_detail_templates_require_a_representative_example_and_do_not_drop_text() -> None:
    template = SOURCE.replace(" />", '><Text id="description">{{/point.description}}</Text></Map>')
    with pytest.raises(ValueError, match="representative example"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": template, "catalog_id": "basic"}, "example_data": {"places": []}}
        )
    with pytest.raises(ValueError, match="text must be inside"):
        validate_custom_artifact_component_data(SOURCE.replace(" />", ">Invisible text</Map>"), {"places": [POINT]})


def test_map_numeric_color_accepts_real_zero_and_preserves_category_as_optional() -> None:
    source = SOURCE.replace(" />", ' color_by="value" value_label="Detections" category_label="Region" />')
    validate_custom_artifact_component_data(
        source, {"places": [{**POINT, "value": 0}, {"lat": -3, "lng": -60, "value": 40}]}
    )
