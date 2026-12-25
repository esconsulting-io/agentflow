"""Keep agent map commands within the zoom range supported by each renderer."""

import pytest

from agentflow_core.artifacts.map_controls import LayeredMapObserved, MapControls


@pytest.mark.parametrize("zoom", [7, 12])
def test_overview_street_level_zoom_returns_actionable_validation_error(zoom):
    with pytest.raises(
        ValueError, match="World overview supports zoom up to 6. Use light or streets for closer detail"
    ):
        MapControls.arguments("map.set_view", {"lat": -3.119, "lng": -60.0217, "zoom": zoom, "basemap": "overview"}, {})


@pytest.mark.parametrize(("basemap", "zoom"), [("overview", 6), ("light", 18), ("streets", 18)])
def test_each_basemap_accepts_its_maximum_supported_zoom(basemap, zoom):
    camera = {"lat": -3.119, "lng": -60.0217, "zoom": zoom, "basemap": basemap}
    assert MapControls.arguments("map.set_view", camera, {}) == camera


def test_layered_map_commands_use_saved_feature_identity_and_verify_applied_state():
    from copy import deepcopy

    content = {
        "schema_version": 2,
        "datasets": {
            "places": {
                "rows": [
                    {"id": "office", "name": "Office", "lat": 40, "lng": -74, "team": "Sales", "frame": "now"},
                    {
                        "id": "old-office",
                        "name": "Former office",
                        "lat": 41,
                        "lng": -73,
                        "team": "Sales",
                        "frame": "before",
                    },
                ],
                "columns": [
                    {"name": key, "type_family": None} for key in ("id", "name", "lat", "lng", "team", "frame")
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
                "dataset": "places",
                "frame_key": "frame",
                "id_key": "id",
                "label_key": "name",
                "lat_key": "lat",
                "lng_key": "lng",
                "color": {"kind": "constant"},
                "filters": [
                    {"key": "team", "label": "Team", "kind": "categorical"},
                    {"key": "lat", "label": "Latitude", "kind": "numeric"},
                ],
            }
        ],
    }
    content["frames"] = [
        {"id": "now", "label": "Now", "start_date": "2026-11-01", "end_date": "2026-11-07"},
        {"id": "before", "label": "Before", "start_date": "2026-10-01", "end_date": "2026-10-07"},
    ]
    content["initial_frame_id"] = "now"
    state = {
        "schema_version": 2,
        "lat": 40.0,
        "lng": -74.0,
        "zoom": 5.0,
        "basemap": "overview",
        "visible_layer_ids": ["offices"],
        "frame_id": "now",
        "selections": [{"layer_id": "offices", "feature_ids": ["office"]}],
        "filters": [
            {"layer_id": "offices", "key": "team", "kind": "categorical", "values": ["Sales"]},
            {"layer_id": "offices", "key": "lat", "kind": "numeric", "min": 40.0, "max": 41.0},
        ],
        "drilldown": [],
    }
    arguments = MapControls.arguments("map.set_state", {"state": state}, {"map_content": content})
    assert MapControls.observed("map.set_state", arguments, state) == state
    native = {**state, "lat": 40.000015, "lng": -73.99998, "zoom": 5.00001}
    assert MapControls.observed("map.set_state", arguments, native) == native
    browser_numeric = deepcopy(native)
    browser_numeric["filters"][1].update(min=40, max=41)
    assert MapControls.observed("map.set_state", arguments, browser_numeric) == browser_numeric
    for basemap in ("light", "streets"):
        detail = {**state, "basemap": basemap, "zoom": -2.0}
        detail_arguments = MapControls.arguments("map.set_state", {"state": detail}, {"map_content": content})
        assert MapControls.observed("map.set_state", detail_arguments, detail) == detail
    assert LayeredMapObserved.model_validate({**state, "lat": 90}).lat == 90
    for latitude in (-85, 85):
        requested = MapControls.arguments(
            "map.set_state", {"state": {**state, "lat": latitude}}, {"map_content": content}
        )
        assert requested["state"]["lat"] == latitude
    for change in (
        lambda value: value.update(visible_layer_ids=["foreign"]),
        lambda value: value["selections"][0].update(feature_ids=["foreign"]),
        lambda value: value["filters"][0].update(values=["Invented team"]),
        lambda value: value.update(frame_id="unknown"),
        lambda value: value.update(frame_id=None),
        lambda value: value["selections"][0].update(feature_ids=["old-office"]),
        lambda value: value.update(lat=85.1, basemap="light"),
        lambda value: value.update(lat=-85.1, basemap="overview"),
        lambda value: value.update(zoom=-2.1, basemap="light"),
        lambda value: value["filters"][1].update(min=True),
    ):
        invalid = deepcopy(state)
        change(invalid)
        with pytest.raises(ValueError):
            MapControls.arguments("map.set_state", {"state": invalid}, {"map_content": content})
    for changed in (
        {"visible_layer_ids": []},
        {"frame_id": "before"},
        {"selections": []},
        {"filters": []},
        {"filters": [state["filters"][0], {**state["filters"][1], "min": 39}]},
        {"drilldown": [{"dataset_id": "other", "version": "1", "region_id": "other"}]},
        {"basemap": "light"},
    ):
        with pytest.raises(ValueError, match="did not apply"):
            MapControls.observed("map.set_state", arguments, {**native, **changed})
    with pytest.raises(ValueError, match="proper versioned map"):
        MapControls.arguments("map.set_state", {"state": state}, {"point_ids": ["office"]})
