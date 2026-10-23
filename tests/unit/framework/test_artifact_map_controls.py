"""Keep agent map commands within the zoom range supported by each renderer."""

import pytest

from framework.artifacts.map_controls import MapControls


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
