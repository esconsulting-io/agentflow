"""View-only operations owned by the existing geographic map component."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, RootModel, model_validator

from framework.artifacts.inspection import INSPECT_OPERATION, InspectArtifact, VisualControls


class SetMapView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: Annotated[float, Field(strict=True, ge=-85, le=85, allow_inf_nan=False)]
    lng: Annotated[float, Field(strict=True, ge=-180, le=180, allow_inf_nan=False)]
    zoom: Annotated[
        float,
        Field(
            strict=True,
            ge=-2,
            le=18,
            allow_inf_nan=False,
            description=(
                "Choose zoom for the geographic extent of the data: 0–3 world, 4–6 country, "
                "6–8 regional (roughly 100 km), 9–11 city, 12–18 streets/buildings. "
                "A regional measurement needs regional context even when centered on a point. "
                "Overview supports only -2–6; light/streets support 0–18."
            ),
        ),
    ]
    basemap: Literal["overview", "light", "streets"] = Field(
        default="light",
        description="Use light for regional context; use streets when street detail is requested.",
    )

    @model_validator(mode="after")
    def supported_zoom(self) -> Self:
        if self.basemap == "overview" and self.zoom > 6:
            raise ValueError("World overview supports zoom up to 6. Use light or streets for closer detail.")
        if self.basemap != "overview" and self.zoom < 0:
            raise ValueError("Detail basemaps require zoom at least zero")
        return self


class FitMapLocations(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SelectMapPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    point_id: Annotated[str, Field(strict=True, min_length=1, max_length=200)]


MAP_OPERATIONS = {
    INSPECT_OPERATION: InspectArtifact,
    "map.set_view": SetMapView,
    "map.fit_locations": FitMapLocations,
    "map.select_point": SelectMapPoint,
}


class MapObserved(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: Annotated[float, Field(strict=True, ge=-90, le=90, allow_inf_nan=False)]
    lng: Annotated[float, Field(strict=True, ge=-570, le=570, allow_inf_nan=False)]
    zoom: Annotated[float, Field(strict=True, ge=-2, le=18, allow_inf_nan=False)]
    basemap: Literal["overview", "light", "streets"]
    selected_point_id: str | None


class MapSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    layer_id: str
    feature_ids: list[str]


class MapCategoryFilter(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    layer_id: str
    key: str
    kind: Literal["categorical"]
    values: list[str | None]


class MapNumericFilter(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    layer_id: str
    key: str
    kind: Literal["numeric"]
    min: float | int | None
    max: float | int | None

    @model_validator(mode="after")
    def ordered(self) -> Self:
        from framework.artifacts.map_content import validate_map_number

        validate_map_number(self.min)
        validate_map_number(self.max)
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("filter minimum exceeds maximum")
        return self


class MapDrilldown(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    dataset_id: str
    version: str
    region_id: str


class LayeredMapObserved(BaseModel):
    """Applied declarative state with the viewer's honest native camera observation."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    schema_version: Literal[2]
    lat: Annotated[float, Field(ge=-90, le=90)]
    lng: Annotated[float, Field(ge=-570, le=570)]
    zoom: Annotated[float, Field(ge=-2, le=18)]
    basemap: Literal["overview", "light", "streets"]
    visible_layer_ids: list[str]
    frame_id: str | None
    selections: list[MapSelection]
    filters: list[Annotated[MapCategoryFilter | MapNumericFilter, Field(discriminator="kind")]]
    drilldown: list[MapDrilldown]

    @model_validator(mode="after")
    def overview_zoom(self) -> Self:
        if self.basemap == "overview" and self.zoom > 6:
            raise ValueError("overview zoom cannot exceed 6")
        return self


class LayeredMapRequestedState(LayeredMapObserved):
    lat: Annotated[float, Field(ge=-85, le=85)]


class SetLayeredMapState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    state: LayeredMapRequestedState = Field(
        description=(
            "Apply layers, filters, frame, selections, drilldown and basemap exactly. "
            "Latitude, longitude and zoom are native navigation targets; "
            "the receipt returns the actual observed camera."
        )
    )


class MapViewState(RootModel[MapObserved | LayeredMapObserved]):
    """Explicit versioned state, preserving existing A2MDX map observations."""


MAP_OPERATIONS["map.set_state"] = SetLayeredMapState


class MapControls:
    state_model = MapViewState
    operations = MAP_OPERATIONS

    @staticmethod
    def arguments(operation: str, values: dict, component: dict) -> dict:
        candidate = MAP_OPERATIONS[operation].model_validate(values).model_dump(mode="json")
        if operation == "map.set_state":
            if "map_content" not in component:
                raise ValueError("Layered state requires a proper versioned map")
            _validate_layered_state(candidate["state"], component["map_content"])
        if operation == "map.select_point" and candidate["point_id"] not in component["point_ids"]:
            raise ValueError("Point ID is not in this map. Read the map's current marker data before retrying.")
        return candidate

    @staticmethod
    def observed(operation: str, arguments: dict, values: dict) -> dict:
        if operation == INSPECT_OPERATION:
            return VisualControls.observed(operation, arguments, values)
        if operation == "map.set_state":
            observed = LayeredMapObserved.model_validate(values).model_dump(mode="json")
            camera_fields = {"lat", "lng", "zoom"}
            # Strict models distinguish booleans from numbers; JSON 1 and 1.0 have the same numeric value.
            if {key: value for key, value in observed.items() if key not in camera_fields} != {
                key: value for key, value in arguments["state"].items() if key not in camera_fields
            }:
                raise ValueError("Viewer did not apply the requested map state")
            return observed
        observed = MapViewState.model_validate(values).root
        if operation == "map.select_point" and (
            not isinstance(observed, MapObserved) or observed.selected_point_id != arguments["point_id"]
        ):
            raise ValueError("Viewer did not select the requested point.")
        return observed.model_dump(mode="json")


def _map_text(value: JsonValue) -> str:
    if not isinstance(value, str):
        raise ValueError("Map feature IDs and non-null categories must be strings")
    return value


def _validate_layered_state(state: dict, content: dict) -> None:
    from framework.artifacts.map_content import CustomMapBoundary, LayeredMapContent, MapBoundary, RegionMapLayer

    saved = LayeredMapContent.model_validate(content)
    from framework.artifacts.map_geography import boundary_regions

    layers = {layer.id: layer for layer in saved.layers}
    if (
        len(state["visible_layer_ids"]) != len(set(state["visible_layer_ids"]))
        or not set(state["visible_layer_ids"]) <= layers.keys()
    ):
        raise ValueError("Visible layers must be unique saved layer IDs")
    if any(layer.frame_key is not None for layer in saved.layers) != (state["frame_id"] is not None):
        raise ValueError("frame_id is required exactly when a layer is framed")
    if state["frame_id"] is not None and state["frame_id"] not in {frame.id for frame in saved.frames}:
        raise ValueError("Unknown map frame")
    selected_layers = set()
    for selection in state["selections"]:
        layer_id = selection["layer_id"]
        if layer_id not in layers or layer_id in selected_layers:
            raise ValueError("Selections require unique saved layer IDs")
        selected_layers.add(layer_id)
        layer = layers[layer_id]
        key = layer.region_key if isinstance(layer, RegionMapLayer) else layer.id_key
        feature_ids = {
            _map_text(row[key])
            for row in saved.datasets[layer.dataset].rows
            if layer.frame_key is None or row[layer.frame_key] == state["frame_id"]
        }
        if isinstance(layer, RegionMapLayer):
            boundary = layer.boundary
            if isinstance(boundary, MapBoundary):
                parent = boundary.parent
                feature_ids = set(
                    boundary_regions(
                        boundary.dataset_id,
                        boundary.version,
                        boundary.level,
                        (parent.dataset_id, parent.version, parent.id) if parent is not None else None,
                    )
                )
            elif isinstance(boundary, CustomMapBoundary):
                feature_ids = {_map_text(row[boundary.feature_id_key]) for row in saved.datasets[boundary.dataset].rows}
        if (
            len(selection["feature_ids"]) != len(set(selection["feature_ids"]))
            or not set(selection["feature_ids"]) <= feature_ids
        ):
            raise ValueError("Selection contains unknown feature IDs for the current frame")
    seen_filters = set()
    for item in state["filters"]:
        identity = (item["layer_id"], item["key"])
        if item["layer_id"] not in layers or identity in seen_filters:
            raise ValueError("Filters require unique saved layer/key pairs")
        seen_filters.add(identity)
        layer = layers[item["layer_id"]]
        spec = next((spec for spec in layer.filters if spec.key == item["key"]), None)
        if spec is None or spec.kind != item["kind"]:
            raise ValueError("Filter is not declared by this map layer")
        if item["kind"] == "categorical":
            categories = {
                None if (value := row[item["key"]]) is None else _map_text(value)
                for row in saved.datasets[layer.dataset].rows
            }
            if len(item["values"]) != len(set(item["values"])) or not set(item["values"]) <= categories:
                raise ValueError("Filter contains unknown category values")
    from framework.artifacts.map_geography import is_ancestor, parent_key, region, region_key

    previous = None
    for step in state["drilldown"]:
        current = region(step["dataset_id"], step["version"], step["region_id"])
        if previous is not None and (parent_key(current) != region_key(previous)):
            raise ValueError("Drilldown must follow exact registered parent identities")
        previous = current
    if previous is not None:
        related = False
        for layer in saved.layers:
            if not isinstance(layer, RegionMapLayer) or not isinstance(layer.boundary, MapBoundary):
                continue
            boundary = layer.boundary
            parent = boundary.parent
            for entry in boundary_regions(
                boundary.dataset_id,
                boundary.version,
                boundary.level,
                (parent.dataset_id, parent.version, parent.id) if parent is not None else None,
            ).values():
                if region_key(entry) == region_key(previous) or is_ancestor(region_key(previous), entry):
                    related = True
                    break
            if related:
                break
        if not related:
            raise ValueError("Drilldown is unrelated to the map's saved region layers")
