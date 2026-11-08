"""Protect the persisted map wire boundary, including measured zero versus missing data."""

from copy import deepcopy

from pydantic import ValidationError
import pytest

from framework.artifacts.map_content import MapContent


def test_map_layers_validate_real_rows_and_preserve_legacy_location_cards():
    legacy = {
        "locations": [{"name": "Supplied address", "address": "User supplied street"}],
        "center": {"lat": 89, "lng": 0},
    }
    assert (
        MapContent.model_validate(legacy).model_dump(mode="json")["locations"][0]["address"] == "User supplied street"
    )
    assert MapContent.model_validate(legacy).model_dump(mode="json")["center"]["lat"] == 89
    content = {
        "schema_version": 2,
        "center": {"lat": 85, "lng": 0},
        "datasets": {
            "positions": {
                "rows": [
                    {"id": "office", "name": "Office", "lat": 40.7, "lng": -74, "value": 0, "frame": "now"},
                    {"id": "office", "name": "Office", "lat": 40.7, "lng": -74, "value": None, "frame": "before"},
                ],
                "columns": [
                    {"name": key, "type_family": None} for key in ("id", "name", "lat", "lng", "value", "frame")
                ],
                "total_rows": 2,
                "truncated": False,
            }
        },
        "layers": [
            {
                "kind": "points",
                "id": "offices",
                "label": "Offices",
                "dataset": "positions",
                "id_key": "id",
                "label_key": "name",
                "lat_key": "lat",
                "lng_key": "lng",
                "value_key": "value",
                "frame_key": "frame",
                "measure": {"label": "Reported value", "unit": None},
                "color": {"kind": "sequential"},
            }
        ],
        "initial_frame_id": "now",
        "frames": [
            {"id": "now", "label": "Now", "start_date": "2026-11-01", "end_date": "2026-11-07"},
            {"id": "before", "label": "Before", "start_date": "2026-10-01", "end_date": "2026-10-07"},
        ],
    }
    saved = MapContent.model_validate(content).model_dump(mode="json")
    assert saved["center"]["lat"] == 85
    detail = {**content, "basemap": "light", "zoom": -2}
    assert MapContent.model_validate(detail).model_dump(mode="json")["zoom"] == -2
    assert [row["value"] for row in saved["datasets"]["positions"]["rows"]] == [0, None]
    polar = deepcopy(content)
    polar["datasets"]["positions"]["rows"][0]["lat"] = 90
    assert MapContent.model_validate(polar).model_dump(mode="json")["datasets"]["positions"]["rows"][0]["lat"] == 90
    # Independent layers can intentionally reuse the same data and feature identities.
    duplicate_layer = deepcopy(content["layers"][0])
    duplicate_layer["id"] = "comparison"
    content["layers"].append(duplicate_layer)
    MapContent.model_validate(content)
    for value in (True, "0", float("inf"), 10**400):
        invalid = deepcopy(content)
        invalid["datasets"]["positions"]["rows"][0]["value"] = value
        with pytest.raises(ValidationError):
            MapContent.model_validate(invalid)
    for mutate in (
        lambda data: data.update(locations=legacy["locations"]),
        lambda data: data["layers"][0].update(dataset="unknown"),
        lambda data: data["datasets"]["positions"]["rows"][0].pop("value"),
        lambda data: data["datasets"]["positions"]["rows"][0].update(frame="unknown"),
        lambda data: data["datasets"]["positions"]["rows"][0].update(lat=91),
        lambda data: data["datasets"]["positions"]["rows"][1].update(frame="now"),
        lambda data: data.update(center={"lat": 85.1, "lng": 0}),
        lambda data: data.update(center={"lat": -85.1, "lng": 0}),
        lambda data: data.update(basemap="light", zoom=-2.1),
    ):
        invalid = deepcopy(content)
        mutate(invalid)
        with pytest.raises(ValidationError):
            MapContent.model_validate(invalid)


def test_registered_map_extent_and_authorized_custom_geometry_preserve_missing_data():
    def dataset(rows):
        return {
            "rows": rows,
            "columns": [
                {"name": key, "type_family": None} for key in dict.fromkeys(key for row in rows for key in row)
            ],
            "total_rows": len(rows),
            "truncated": False,
        }

    content = {
        "schema_version": 2,
        "datasets": {
            "values": dataset([{"region": "ne:admin0:USA", "value": 0}, {"region": "ne:admin0:CAN", "value": None}])
        },
        "layers": [
            {
                "kind": "regions",
                "id": "reported",
                "label": "Reported",
                "dataset": "values",
                "boundary": {"dataset_id": "natural-earth-admin0-10m", "version": "5.1.1", "level": "country"},
                "region_key": "region",
                "value_key": "value",
                "color": {"kind": "sequential"},
            }
        ],
    }
    saved = MapContent.model_validate(content).model_dump(mode="json")
    assert [row["value"] for row in saved["datasets"]["values"]["rows"]] == [0, None]
    empty = deepcopy(content)
    empty["datasets"]["values"] = dataset([])
    MapContent.model_validate(empty)
    for boundary in (
        {"dataset_id": "natural-earth-admin0-10m", "version": "5.1.1", "level": "county"},
        {
            "dataset_id": "natural-earth-admin0-10m",
            "version": "5.1.1",
            "level": "country",
            "parent": {"dataset_id": "natural-earth-continent-10m", "version": "5.1.1", "id": "ne:continent:europe"},
        },
    ):
        bad = deepcopy(content)
        bad["layers"][0]["boundary"] = boundary
        with pytest.raises(ValidationError):
            MapContent.model_validate(bad)
    # Census states have an exact cross-dataset/version parent, not a same-version country alias.
    states = deepcopy(content)
    states["datasets"]["values"] = dataset([{"region": "us:state:2025:01", "value": 0}])
    states["layers"][0]["boundary"] = {
        "dataset_id": "us-census-boundary-2025-5m",
        "version": "2025-5m",
        "level": "state",
        "parent": {"dataset_id": "natural-earth-admin0-10m", "version": "5.1.1", "id": "ne:admin0:USA"},
    }
    MapContent.model_validate(states)
    states["layers"][0]["boundary"]["parent"]["version"] = "2025-5m"
    with pytest.raises(ValidationError, match="dataset or version"):
        MapContent.model_validate(states)
    custom = deepcopy(content)
    custom["datasets"]["values"] = dataset([{"region": "supplied", "value": 0}])
    polygon = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]}
    custom["datasets"]["geometry"] = dataset([{"id": "supplied", "geometry": polygon}])
    custom["layers"][0]["boundary"] = {
        "kind": "custom",
        "dataset": "geometry",
        "feature_id_key": "id",
        "geometry_key": "geometry",
    }
    with pytest.raises(ValidationError, match="authorized dataset ref"):
        MapContent.model_validate(custom)
    custom["datasets"]["geometry"]["source"] = {
        "cache_id": "cr_fixture",
        "tool_name": "supplied_geometry",
        "tool_call_id": "call_geometry",
    }
    MapContent.model_validate(custom)
    custom["datasets"]["geometry"]["rows"][0]["geometry"]["coordinates"][0][-1] = [0, 1]
    with pytest.raises(ValidationError, match="exact closure"):
        MapContent.model_validate(custom)
