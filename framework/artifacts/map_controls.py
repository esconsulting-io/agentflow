"""View-only operations owned by the existing geographic map component."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class SetMapView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: Annotated[float, Field(strict=True, ge=-85, le=85, allow_inf_nan=False)]
    lng: Annotated[float, Field(strict=True, ge=-180, le=180, allow_inf_nan=False)]
    zoom: Annotated[float, Field(strict=True, ge=0, le=18, allow_inf_nan=False)]
    basemap: Literal["overview", "light", "streets"] = "light"


class FitMapLocations(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SelectMapPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    point_id: Annotated[str, Field(strict=True, min_length=1, max_length=200)]


MAP_OPERATIONS = {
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


class MapControls:
    state_model = MapObserved
    operations = MAP_OPERATIONS

    @staticmethod
    def arguments(operation: str, values: dict, component: dict) -> dict:
        candidate = MAP_OPERATIONS[operation].model_validate(values).model_dump(mode="json")
        if operation == "map.select_point" and candidate["point_id"] not in component["point_ids"]:
            raise ValueError("Point ID is not in this map. Read the map's current marker data before retrying.")
        return candidate

    @staticmethod
    def observed(operation: str, arguments: dict, values: dict) -> dict:
        observed = MapObserved.model_validate(values)
        if operation == "map.select_point" and observed.selected_point_id != arguments["point_id"]:
            raise ValueError("Viewer did not select the requested point.")
        return observed.model_dump(mode="json")
