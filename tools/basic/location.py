"""
Location Detection Tool

Detects user location from explicit client-provided coordinates.

Server-side IP geolocation is intentionally not used because it resolves the
backend egress IP, not the end user's device location.
"""

from typing import Annotated, Any, Literal

import httpx
from pydantic import Field

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import LocationResult

logger = get_logger()
_MISSING = object()
_LATITUDE_KEYS = ("latitude", "lat")
_LONGITUDE_KEYS = ("longitude", "lon", "lng")
_ACCURACY_KEYS = ("accuracy_meters", "accuracy")

LocationMethod = Literal["auto", "manual"]
Latitude = Annotated[float | None, Field(ge=-90, le=90)]
Longitude = Annotated[float | None, Field(ge=-180, le=180)]


@tool(
    agent=MAIN_AGENT_NAME,
    label="Get User Location",
    icon="map_pin",
    icon_color="green",
    tags=["location", "geolocation", "utility"],
    group="Basic Utilities",
    description="Resolve a user location from browser/client-provided coordinates",
)
async def get_user_location(
    method: LocationMethod = "auto",
    latitude: Latitude = None,  # For manual location setting
    longitude: Longitude = None,  # For manual location setting
    **_kwargs,  # Framework-injected context
) -> LocationResult:
    """
    Resolve the user's current location from explicit coordinates.

    This tool can determine the user's location through:
    - Manual coordinates (when lat/lon provided)
    - Browser geolocation API coordinates passed from the client

    Server-side IP geolocation is disabled. The backend only sees server egress
    IPs, so reporting that as the user's location would be misleading.

    Args:
        method (str): Detection method - "auto" or "manual".
        latitude (float, optional): Manual latitude for precise location
        longitude (float, optional): Manual longitude for precise location
        **kwargs: Framework-injected context parameters

    Returns:
        LocationResult: Structured location data with coordinates, address, and metadata

    Raises:
        Exception: If location detection fails
    """

    logger.info(f"Starting location detection with method: {method}")

    try:
        if method not in {"auto", "manual"}:
            raise ToolError(
                "method must be 'auto' or 'manual'. Server-side IP geolocation is disabled.",
                tool_name="get_user_location",
                error_type="INVALID_LOCATION_METHOD",
                is_retryable=False,
            )
        if method == "manual" or latitude is not None or longitude is not None:
            if latitude is None or longitude is None:
                raise ToolError(
                    "Both latitude and longitude are required to resolve a user location.",
                    tool_name="get_user_location",
                    error_type="LOCATION_COORDINATES_REQUIRED",
                    is_retryable=False,
                )
            latitude, longitude = _validate_coordinates(latitude, longitude)

            logger.info("Using manual location coordinates")

            location_data = await _reverse_geocode(latitude, longitude)

            return LocationResult(
                latitude=latitude,
                longitude=longitude,
                city=location_data.get("city"),
                region=location_data.get("region"),
                country=location_data.get("country"),
                country_code=location_data.get("country_code"),
                timezone=location_data.get("timezone"),
                accuracy_meters=1.0,  # Manual input is precise
                detection_method="manual",
                formatted_address=location_data.get("formatted_address"),
                map_url=f"https://www.openstreetmap.org/?mlat={latitude}&mlon={longitude}&zoom=12",
            )

        browser_location = _extract_browser_location(_kwargs)
        if browser_location is not None:
            latitude, longitude, metadata = browser_location

            logger.info("Using browser-provided location coordinates")

            location_data = await _reverse_geocode(latitude, longitude)
            location_data = _merge_browser_location_metadata(location_data, metadata)

            return LocationResult(
                latitude=latitude,
                longitude=longitude,
                city=location_data.get("city"),
                region=location_data.get("region"),
                country=location_data.get("country"),
                country_code=location_data.get("country_code"),
                timezone=location_data.get("timezone"),
                accuracy_meters=_coerce_optional_accuracy(metadata),
                detection_method="browser_geolocation",
                formatted_address=location_data.get("formatted_address"),
                map_url=f"https://www.openstreetmap.org/?mlat={latitude}&mlon={longitude}&zoom=12",
            )

        raise ToolError(
            "Browser location was not provided by the client. Send Geolocation API coordinates in session context "
            "or pass latitude and longitude explicitly. Server-side IP geolocation is disabled because it would "
            "identify the backend egress IP, not the user's device location.",
            tool_name="get_user_location",
            error_type="LOCATION_COORDINATES_REQUIRED",
            is_retryable=False,
        )

    except ToolError:
        raise
    except Exception as e:
        logger.error(f"Location detection failed: {e}")
        raise ToolError(
            f"Location detection failed: {e}",
            tool_name="get_user_location",
            error_type="LOCATION_DETECTION_FAILED",
            is_retryable=True,
        ) from e


def _coerce_coordinate(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool):
        raise ToolError(
            f"{field_name} must be a number.",
            tool_name="get_user_location",
            error_type="INVALID_COORDINATES",
            is_retryable=False,
        )
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ToolError(
            f"{field_name} must be a number.",
            tool_name="get_user_location",
            error_type="INVALID_COORDINATES",
            is_retryable=False,
        ) from exc


def _validate_coordinates(latitude: Any, longitude: Any) -> tuple[float, float]:
    latitude = _coerce_coordinate(latitude, field_name="latitude")
    longitude = _coerce_coordinate(longitude, field_name="longitude")
    if not -90 <= latitude <= 90:
        raise ToolError(
            "Latitude must be between -90 and 90.",
            tool_name="get_user_location",
            error_type="INVALID_COORDINATES",
            is_retryable=False,
        )
    if not -180 <= longitude <= 180:
        raise ToolError(
            "Longitude must be between -180 and 180.",
            tool_name="get_user_location",
            error_type="INVALID_COORDINATES",
            is_retryable=False,
        )
    return latitude, longitude


def _first_present(source: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in source:
            return source[key]
    return _MISSING


def _extract_browser_location(kwargs: dict[str, Any]) -> tuple[float, float, dict[str, Any]] | None:
    """Read the browser_location normalized by request_preparation.

    ``request_preparation._extract_browser_location_context`` is the single
    place that pulls and whitelists client geolocation off session context; it
    publishes the result under ``request_context["browser_location"]``.
    """
    request_context = kwargs.get("request_context")
    if not isinstance(request_context, dict):
        return None
    candidate = request_context.get("browser_location")
    if not isinstance(candidate, dict):
        return None

    latitude = _first_present(candidate, _LATITUDE_KEYS)
    longitude = _first_present(candidate, _LONGITUDE_KEYS)
    if latitude is _MISSING and longitude is _MISSING:
        return None
    if latitude is _MISSING or longitude is _MISSING:
        raise ToolError(
            "Browser location must include both latitude and longitude.",
            tool_name="get_user_location",
            error_type="LOCATION_COORDINATES_REQUIRED",
            is_retryable=False,
        )
    latitude, longitude = _validate_coordinates(latitude, longitude)
    return latitude, longitude, candidate


def _coerce_optional_accuracy(metadata: dict[str, Any]) -> float | None:
    accuracy = _first_present(metadata, _ACCURACY_KEYS)
    if accuracy is _MISSING or accuracy is None or isinstance(accuracy, bool):
        return None
    try:
        accuracy_meters = float(accuracy)
    except (TypeError, ValueError):
        return None
    return accuracy_meters if accuracy_meters >= 0 else None


def _optional_string(metadata: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _merge_browser_location_metadata(location_data: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    merged = dict(location_data)
    fallback_fields = {
        "city": ("city",),
        "region": ("region",),
        "country": ("country",),
        "country_code": ("country_code",),
        "timezone": ("timezone",),
        "formatted_address": ("formatted_address", "address"),
    }
    for result_key, metadata_keys in fallback_fields.items():
        if merged.get(result_key):
            continue
        value = _optional_string(metadata, *metadata_keys)
        if value:
            merged[result_key] = value.upper() if result_key == "country_code" else value
    return merged


async def _reverse_geocode(latitude: float, longitude: float) -> dict[str, Any]:
    """Convert coordinates to address information using reverse geocoding."""
    try:
        # Using OpenStreetMap Nominatim API (free, no API key required)
        async with httpx.AsyncClient(timeout=10.0) as client:
            url = "https://nominatim.openstreetmap.org/reverse"
            params = {
                "lat": latitude,
                "lon": longitude,
                "format": "json",
                "addressdetails": 1,
            }
            headers = {"User-Agent": "AgentFlow/1.0 (Location Detection Tool)"}

            response = await client.get(url, params=params, headers=headers)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise TypeError("Reverse geocoding response was not an object")

            address = data.get("address", {})
            if not isinstance(address, dict):
                address = {}

            return {
                "city": address.get("city") or address.get("town") or address.get("village"),
                "region": address.get("state") or address.get("province"),
                "country": address.get("country"),
                "country_code": address.get("country_code", "").upper(),
                "timezone": None,  # Nominatim doesn't provide timezone
                "formatted_address": data.get("display_name", f"{latitude}, {longitude}"),
            }

    except (httpx.HTTPError, KeyError, ValueError, TypeError) as e:
        logger.warning(f"Reverse geocoding failed: {e}")
        return {
            "city": None,
            "region": None,
            "country": None,
            "country_code": None,
            "timezone": None,
            "formatted_address": f"{latitude}, {longitude}",
        }
