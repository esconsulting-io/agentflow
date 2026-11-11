"""Strict geographic map content; legacy location cards retain their persisted shape."""

from datetime import date
import math
import sys
from typing import Annotated, Any, Literal

from pydantic import Field, RootModel, field_validator, model_validator

from framework.artifacts.inline_visuals import (
    Coordinates,
    MapContent as LocationMapContent,
    Number,
    Text,
    VisualDataset,
    VisualModel,
)
from framework.artifacts.map_geography import boundary_regions

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")]


class GeographyReference(VisualModel):
    dataset_id: Text
    version: Text
    id: Text


class MapBoundary(VisualModel):
    dataset_id: Text
    version: Text
    level: Literal["continent", "country", "admin1", "state", "county"]
    parent: GeographyReference | None = None

    def scope_regions(self) -> dict[str, dict[str, Any]]:
        """Every registered region this boundary declares, keyed by region id."""
        parent = self.parent
        return boundary_regions(
            self.dataset_id,
            self.version,
            self.level,
            (parent.dataset_id, parent.version, parent.id) if parent is not None else None,
        )


class CustomMapBoundary(VisualModel):
    kind: Literal["custom"]
    dataset: Identifier
    feature_id_key: Text
    geometry_key: Text


class MapFilter(VisualModel):
    key: Text
    label: Text
    kind: Literal["categorical", "numeric"]


class MapMeasure(VisualModel):
    label: Text
    unit: Text | None


class MapColor(VisualModel):
    kind: Literal["constant", "sequential", "diverging", "categorical"]
    domain: Annotated[list[Number], Field(min_length=2, max_length=2)] | None = None
    midpoint: Number | None = None

    @model_validator(mode="after")
    def validate_scale(self) -> "MapColor":
        if self.domain is not None and self.domain[0] > self.domain[1]:
            raise ValueError("color domain must be ascending")
        if self.midpoint is not None:
            if self.kind != "diverging":
                raise ValueError("midpoint requires diverging color")
            if self.domain is not None and not self.domain[0] <= self.midpoint <= self.domain[1]:
                raise ValueError("midpoint must lie within color domain")
        if self.kind in {"constant", "categorical"} and self.domain is not None:
            raise ValueError("numeric domain requires a numeric color scale")
        return self


class MapSource(VisualModel):
    id: Identifier
    label: Text
    url: Annotated[str, Field(pattern=r"^https?://[^\s]+$")] | None = None
    as_of: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None = None

    @model_validator(mode="after")
    def validate_date(self) -> "MapSource":
        if self.as_of is not None:
            date.fromisoformat(self.as_of)
        return self


class MapFrame(VisualModel):
    id: Identifier
    label: Text
    start_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
    end_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]

    @model_validator(mode="after")
    def validate_dates(self) -> "MapFrame":
        if date.fromisoformat(self.end_date) < date.fromisoformat(self.start_date):
            raise ValueError("frame end_date precedes start_date")
        return self


class MapLayer(VisualModel):
    id: Identifier
    label: Text
    dataset: Identifier
    source_ids: list[Identifier] = Field(default_factory=list)
    frame_key: Text | None = None
    filters: list[MapFilter] = Field(default_factory=list)


class ValuedMapLayer(MapLayer):
    value_key: Text | None = None
    category_key: Text | None = None
    measure: MapMeasure | None = None
    color: MapColor

    @model_validator(mode="after")
    def validate_color_mapping(self) -> "ValuedMapLayer":
        if self.color.kind in {"sequential", "diverging"} and self.value_key is None:
            raise ValueError("numeric color requires value_key")
        if self.color.kind == "categorical" and self.category_key is None:
            raise ValueError("categorical color requires category_key")
        if self.measure is not None and self.value_key is None:
            raise ValueError("measure requires value_key")
        return self


class PointMapLayer(ValuedMapLayer):
    kind: Literal["points"]
    id_key: Text
    label_key: Text
    lat_key: Text
    lng_key: Text
    description_key: Text | None = None
    size_by_value: bool = False

    @model_validator(mode="after")
    def validate_size(self) -> "PointMapLayer":
        if self.size_by_value and self.value_key is None:
            raise ValueError("size_by_value requires value_key")
        return self


class RegionMapLayer(ValuedMapLayer):
    kind: Literal["regions"]
    boundary: MapBoundary | CustomMapBoundary
    region_key: Text


class LineMapLayer(ValuedMapLayer):
    kind: Literal["lines"]
    id_key: Text
    label_key: Text
    path_key: Text
    directed: bool = False
    width_by_value: bool = False

    @model_validator(mode="after")
    def validate_width(self) -> "LineMapLayer":
        if self.width_by_value and self.value_key is None:
            raise ValueError("width_by_value requires value_key")
        return self


class DensityMapLayer(MapLayer):
    kind: Literal["density"]
    id_key: Text
    lat_key: Text
    lng_key: Text
    weight_key: Text
    measure: MapMeasure


Layer = Annotated[PointMapLayer | RegionMapLayer | LineMapLayer | DensityMapLayer, Field(discriminator="kind")]


class GeographyDataset(VisualModel):
    dataset_id: Text
    version: Text


class GeographySnapshot(VisualModel):
    region_index_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    geometry_assets_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    datasets: list[GeographyDataset]


class MapCameraCoordinates(Coordinates):
    lat: Annotated[Number, Field(ge=-85, le=85)]


class LayeredMapContent(VisualModel):
    schema_version: Literal[2]
    title: str | None = None
    subtitle: str | None = None
    basemap: Literal["overview", "light", "streets"] = "overview"
    center: MapCameraCoordinates | None = None
    zoom: Number | None = Field(default=None, ge=-2, le=18)
    datasets: dict[Identifier, VisualDataset]
    geography_snapshot: GeographySnapshot | None = None
    layers: list[Layer] = Field(min_length=1)
    sources: list[MapSource] = Field(default_factory=list)
    frames: list[MapFrame] = Field(default_factory=list)
    initial_frame_id: Identifier | None = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("schema_version must be the integer 2")
        return value

    @model_validator(mode="after")
    def validate_references(self) -> "LayeredMapContent":
        for label, entries in (("layer", self.layers), ("source", self.sources), ("frame", self.frames)):
            ids = [entry.id for entry in entries]
            if len(ids) != len(set(ids)):
                raise ValueError(f"duplicate {label} id")
        if self.basemap == "overview" and self.zoom is not None and self.zoom > 6:
            raise ValueError("overview zoom cannot exceed 6")
        selected_boundaries = sorted(
            {
                (layer.boundary.dataset_id, layer.boundary.version)
                for layer in self.layers
                if isinstance(layer, RegionMapLayer) and isinstance(layer.boundary, MapBoundary)
            }
        )
        if (
            self.geography_snapshot is not None
            and [(item.dataset_id, item.version) for item in self.geography_snapshot.datasets] != selected_boundaries
        ):
            raise ValueError("geography_snapshot must identify exactly the referenced registered datasets")
        source_ids = {source.id for source in self.sources}
        frame_ids = {frame.id for frame in self.frames}
        if self.initial_frame_id is not None and self.initial_frame_id not in frame_ids:
            raise ValueError("initial_frame_id is not a declared frame")
        framed = any(layer.frame_key is not None for layer in self.layers)
        if framed != (self.initial_frame_id is not None):
            raise ValueError("initial_frame_id is required exactly when a layer is framed")
        for layer in self.layers:
            if layer.dataset not in self.datasets:
                raise ValueError(f"layer {layer.id!r} references unknown dataset")
            if not set(layer.source_ids) <= source_ids or len(layer.source_ids) != len(set(layer.source_ids)):
                raise ValueError(f"layer {layer.id!r} has invalid source_ids")
            if layer.frame_key is not None and not frame_ids:
                raise ValueError("frame_key requires declared frames")
            registered_ids, custom_ids = self._layer_feature_scope(layer)
            self._validate_layer_rows(layer, frame_ids, registered_ids, custom_ids)
        return self

    def _layer_feature_scope(self, layer: Layer) -> tuple[set[str] | None, set[str] | None]:
        """The region ids a region layer may use: (registered boundary scope, custom geometry ids)."""
        custom_ids: set[str] | None = None
        registered_ids: set[str] | None = None
        if isinstance(layer, RegionMapLayer) and isinstance(layer.boundary, MapBoundary):
            boundary = layer.boundary
            registered_ids = set(boundary.scope_regions())
            if not registered_ids:
                raise ValueError("Declared boundary scope contains no supported regions")
        if isinstance(layer, RegionMapLayer) and isinstance(layer.boundary, CustomMapBoundary):
            boundary = layer.boundary
            if boundary.dataset not in self.datasets:
                raise ValueError("custom boundary references an unknown dataset")
            geometry_dataset = self.datasets[boundary.dataset]
            if geometry_dataset.source is None:
                raise ValueError("custom boundaries require an authorized dataset ref, not authored rows")
            if not {boundary.feature_id_key, boundary.geometry_key} <= {
                column.name for column in geometry_dataset.columns
            }:
                raise ValueError("custom boundary maps undeclared dataset columns")
            custom_ids = set()
            for feature in geometry_dataset.rows:
                feature_id = feature.get(boundary.feature_id_key)
                if not isinstance(feature_id, str) or not feature_id or feature_id in custom_ids:
                    raise ValueError("custom geometry needs unique exact feature ids")
                custom_ids.add(feature_id)
                _validate_geometry(feature.get(boundary.geometry_key))
        return registered_ids, custom_ids

    def _validate_layer_rows(
        self,
        layer: Layer,
        frame_ids: set[str],
        registered_ids: set[str] | None,
        custom_ids: set[str] | None,
    ) -> None:
        filter_keys = [item.key for item in layer.filters]
        if len(filter_keys) != len(set(filter_keys)):
            raise ValueError("duplicate layer filter key")
        mapped_keys = set(filter_keys)
        for field in (
            "frame_key",
            "region_key",
            "id_key",
            "label_key",
            "lat_key",
            "lng_key",
            "path_key",
            "value_key",
            "category_key",
            "description_key",
            "weight_key",
        ):
            key = getattr(layer, field, None)
            if key is not None:
                mapped_keys.add(key)
        columns = {column.name for column in self.datasets[layer.dataset].columns}
        if self.datasets[layer.dataset].rows and not mapped_keys <= columns:
            raise ValueError(f"layer {layer.id!r} maps undeclared dataset columns")
        seen: set[tuple[str | None, str]] = set()
        for row in self.datasets[layer.dataset].rows:
            frame = None
            if layer.frame_key is not None:
                frame = row.get(layer.frame_key)
                if not isinstance(frame, str) or frame not in frame_ids:
                    raise ValueError(f"layer {layer.id!r} has an unknown or missing frame")
            identity_key = layer.region_key if isinstance(layer, RegionMapLayer) else layer.id_key
            identity = row.get(identity_key)
            if not isinstance(identity, str) or not identity:
                raise ValueError(f"layer {layer.id!r} requires an exact string feature id")
            if (frame, identity) in seen:
                raise ValueError(f"layer {layer.id!r} has duplicate feature ids within a frame")
            seen.add((frame, identity))
            if custom_ids is not None and identity not in custom_ids:
                raise ValueError("region id is absent from the supplied custom boundary snapshot")
            if registered_ids is not None and identity not in registered_ids:
                raise ValueError("region ID does not match the declared boundary level/parent scope")
            for filter_spec in layer.filters:
                if filter_spec.kind == "numeric":
                    _numeric_cell(row, filter_spec.key)
                elif filter_spec.key not in row or (
                    row[filter_spec.key] is not None and not isinstance(row[filter_spec.key], str)
                ):
                    raise ValueError("categorical filters require string values or explicit null")
            if isinstance(layer, (PointMapLayer, LineMapLayer)) and (
                not isinstance(row.get(layer.label_key), str) or not row[layer.label_key]
            ):
                raise ValueError(f"layer {layer.id!r} requires a feature label")
            if isinstance(layer, (PointMapLayer, DensityMapLayer)):
                Coordinates.model_validate({"lat": row.get(layer.lat_key), "lng": row.get(layer.lng_key)})
            if isinstance(layer, LineMapLayer):
                path = row.get(layer.path_key)
                if not isinstance(path, list) or len(path) < 2:
                    raise ValueError("line path must contain at least two supplied coordinates")
                for position in path:
                    Coordinates.model_validate(position)
            if isinstance(layer, ValuedMapLayer):
                if layer.value_key is not None:
                    value = _numeric_cell(row, layer.value_key)
                    if (
                        value is not None
                        and value < 0
                        and (
                            isinstance(layer, PointMapLayer)
                            and layer.size_by_value
                            or isinstance(layer, LineMapLayer)
                            and layer.width_by_value
                        )
                    ):
                        raise ValueError("size and width mappings cannot be negative")
                if layer.category_key is not None and (
                    layer.category_key not in row
                    or (row[layer.category_key] is not None and not isinstance(row[layer.category_key], str))
                ):
                    raise ValueError("category must be a string or explicit null")
            if isinstance(layer, DensityMapLayer):
                weight = _numeric_cell(row, layer.weight_key)
                if weight is not None and weight < 0:
                    raise ValueError("density weight cannot be negative")


def _validate_geometry(value: object) -> None:
    if not isinstance(value, dict) or set(value) != {"type", "coordinates"}:
        raise ValueError("custom geometry must be a GeoJSON Polygon or MultiPolygon")
    kind, coordinates = value["type"], value["coordinates"]
    if kind not in {"Polygon", "MultiPolygon"} or not isinstance(coordinates, list) or not coordinates:
        raise ValueError("custom geometry must contain Polygon or MultiPolygon coordinates")
    polygons = [coordinates] if kind == "Polygon" else coordinates
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            raise ValueError("a polygon requires an exterior ring")
        for ring in polygon:
            if not isinstance(ring, list) or len(ring) < 4 or ring[0] != ring[-1]:
                raise ValueError("polygon rings require at least four positions and exact closure")
            for position in ring:
                if not isinstance(position, list) or len(position) != 2:
                    raise ValueError("GeoJSON positions must be supplied longitude/latitude pairs")
                Coordinates.model_validate({"lng": position[0], "lat": position[1]})


def _numeric_cell(row: dict, key: str) -> int | float | None:
    if key not in row:
        raise ValueError(f"missing mapped numeric column {key!r}")
    value = row[key]
    return validate_map_number(value)


def validate_map_number(value: object) -> int | float | None:
    """JSON numeric mappings must remain finite when decoded by the browser."""
    if value is None:
        return None
    if type(value) is int:
        if abs(value) > sys.float_info.max:
            raise ValueError("map values must remain finite in the browser")
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise ValueError("map values must be finite numbers or explicit null")


class MapContent(RootModel[LocationMapContent | LayeredMapContent]):
    """Disjoint legacy and versioned payloads; mixed forms fail validation."""
