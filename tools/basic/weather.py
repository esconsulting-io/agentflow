from datetime import datetime
from typing import Annotated, Any, Literal, NoReturn

import httpx
from pydantic import Field

from framework import tool
from framework.exceptions import ToolError
from framework.integrations.manifests import integration_error_details
from framework.models.core_models import RetryConfig, RetryStrategy
from framework.security.redaction import redact_text
from framework.services.tenant_external_api_key_service import resolve_external_api_key

OPENWEATHER_INTEGRATION_ID = "openweather"
MAX_WEATHER_LOCATION_CHARS = 200
MAX_WEATHER_ERROR_CHARS = 500

WeatherLocation = Annotated[str, Field(min_length=1, max_length=MAX_WEATHER_LOCATION_CHARS)]


def _validate_location(location: Any, *, tool_name: str) -> str:
    if not isinstance(location, str):
        raise ToolError("location must be a string", tool_name=tool_name, error_type="VALIDATION_ERROR")
    if location != location.strip():
        raise ToolError(
            "location must not have surrounding whitespace",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    if not location:
        raise ToolError("location is required", tool_name=tool_name, error_type="VALIDATION_ERROR")
    if len(location) > MAX_WEATHER_LOCATION_CHARS:
        raise ToolError(
            f"location cannot exceed {MAX_WEATHER_LOCATION_CHARS} characters",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    return location


def _configuration_error(message: str, *, tool_name: str) -> ToolError:
    return ToolError(
        message,
        tool_name=tool_name,
        error_type="CONFIGURATION_ERROR",
        is_retryable=False,
        details=integration_error_details(OPENWEATHER_INTEGRATION_ID),
    )


def _raise_provider_error(status: int, *, tool_name: str, location: str, raw: str) -> NoReturn:
    if status == 404:
        message = (
            f"Location '{location}' not found. Try using full state names for "
            "US cities (e.g., 'Boston, Massachusetts' instead of 'Boston, MA')"
        )
        error_type = "VALIDATION_ERROR"
        is_retryable = False
    elif status == 401:
        raise _configuration_error(
            "OpenWeatherMap rejected the configured key - an admin can update it in Integrations settings.",
            tool_name=tool_name,
        )
    else:
        # Other non-2xx (4xx that isn't 404/401, or 5xx). 5xx is retryable; the
        # framework retry set covers network/timeout errors but not HTTPStatusError,
        # so we surface a structured ToolError here rather than raise_for_status().
        redacted = redact_text(raw, max_chars=MAX_WEATHER_ERROR_CHARS)
        message = f"Weather API error: {status} - {redacted}"
        error_type = "PROVIDER_ERROR"
        is_retryable = True
    raise ToolError(
        message,
        tool_name=tool_name,
        error_type=error_type,
        is_retryable=is_retryable,
    )


def _raise_provider_payload_error(exc: Exception, *, tool_name: str, location: str) -> NoReturn:
    if isinstance(exc, KeyError):
        detail = "missing field"
    elif isinstance(exc, IndexError):
        detail = "missing list item"
    else:
        detail = "unexpected field shape"
    raise ToolError(
        f"Weather API returned an incomplete response for '{location}' ({detail}).",
        tool_name=tool_name,
        error_type="PROVIDER_ERROR",
        is_retryable=True,
    ) from exc


def _validate_wind_payload(value: Any, *, tool_name: str, location: str) -> dict:
    if not isinstance(value, dict):
        _raise_provider_payload_error(TypeError("wind must be an object"), tool_name=tool_name, location=location)
    return value


@tool(
    label="Get Current Weather",
    icon="cloud",
    icon_color="blue",
    tags=["weather", "current", "temperature", "conditions"],
    group="Weather & Environment",
    retry_config=RetryConfig(
        strategy=RetryStrategy.EXPONENTIAL,
        max_retries=3,
        delay=1.0,
        backoff_factor=2.0,
        max_retry_time=30.0,
    ),
    integration_dependencies=({"provider_id": "openweather", "capability": "current_weather"},),
)
async def get_current_weather(
    location: WeatherLocation,
    units: Literal["metric", "imperial", "kelvin"] = "imperial",
) -> dict:
    """
    Get the current weather for a named place from OpenWeatherMap.

    Returns location, current_time, temperature (current, feels_like, min, max, units), conditions, humidity,
    pressure, visibility and wind. For the coming days use get_weather_forecast. Errors: VALIDATION_ERROR when the
    place is not found (retry with full city and state names), CONFIGURATION_ERROR when no OpenWeatherMap key is
    configured, PROVIDER_ERROR for other provider failures (retryable).

    Args:
        location: Place name as city, state, country, e.g. "Boston, Massachusetts, US".
            Use FULL names for U.S. cities and states, not abbreviations.
        units: Temperature units. Valid values: metric (Celsius), imperial (Fahrenheit), kelvin.

    Returns:
        dict: Current weather information including temperature, conditions, humidity, etc.
    """
    location = _validate_location(location, tool_name="get_current_weather")

    api_key = await resolve_external_api_key(OPENWEATHER_INTEGRATION_ID)
    if not api_key:
        raise _configuration_error(
            "No OpenWeatherMap key is configured - an admin can add one in Integrations settings.",
            tool_name="get_current_weather",
        )

    weather_url = "https://api.openweathermap.org/data/2.5/weather"
    params = {"q": location, "appid": api_key, "units": units}

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
        headers={"User-Agent": "AgentFlow-Weather-Tool/1.0"},
    ) as client:
        response = await client.get(weather_url, params=params)
        if response.status_code != 200:
            _raise_provider_error(
                response.status_code,
                tool_name="get_current_weather",
                location=location,
                raw=response.text,
            )

        data = response.json()

        try:
            wind = _validate_wind_payload(data["wind"], tool_name="get_current_weather", location=location)
            return {
                "location": f"{data['name']}, {data['sys']['country']}",
                "current_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "temperature": {
                    "current": data["main"]["temp"],
                    "feels_like": data["main"]["feels_like"],
                    "min": data["main"]["temp_min"],
                    "max": data["main"]["temp_max"],
                    "units": ("°C" if units == "metric" else "°F" if units == "imperial" else "K"),
                },
                "conditions": {
                    "main": data["weather"][0]["main"],
                    "description": data["weather"][0]["description"],
                },
                "humidity": f"{data['main']['humidity']}%",
                "pressure": f"{data['main']['pressure']} hPa",
                "visibility": f"{data.get('visibility', 'N/A')} meters",
                "wind": {
                    "speed": wind.get("speed", 0),
                    "direction": wind.get("deg", 0),
                },
            }
        except (KeyError, TypeError, IndexError) as exc:
            _raise_provider_payload_error(exc, tool_name="get_current_weather", location=location)


@tool(
    label="Get Weather Forecast",
    icon="cloud",
    tags=["weather", "forecast", "future", "temperature"],
    group="Weather & Environment",
    retry_config=RetryConfig(
        strategy=RetryStrategy.EXPONENTIAL,
        max_retries=3,
        delay=1.0,
        backoff_factor=2.0,
        max_retry_time=30.0,
    ),
    integration_dependencies=({"provider_id": "openweather", "capability": "weather_forecast"},),
)
async def get_weather_forecast(
    location: WeatherLocation,
    units: Literal["metric", "imperial", "kelvin"] = "imperial",
) -> dict:
    """
    Get a 5-day weather forecast for a named place from OpenWeatherMap.

    Returns daily_summaries (per date: temp_min, temp_max, avg_humidity, max_precipitation, most_common_condition)
    and detailed_forecast, the first 20 three-hour intervals (about 2.5 days). For conditions right now use
    get_current_weather. Errors: VALIDATION_ERROR when the place is not found (retry with full city and state names),
    CONFIGURATION_ERROR when no OpenWeatherMap key is configured, PROVIDER_ERROR for other provider failures
    (retryable).

    Args:
        location: Place name as city, state, country, e.g. "Boston, Massachusetts, US".
            Use FULL names for U.S. cities and states, not abbreviations.
        units: Temperature units. Valid values: metric (Celsius), imperial (Fahrenheit), kelvin.

    Returns:
        dict: 5-day forecast with 3-hour intervals, includes daily summaries
    """
    location = _validate_location(location, tool_name="get_weather_forecast")

    api_key = await resolve_external_api_key(OPENWEATHER_INTEGRATION_ID)
    if not api_key:
        raise _configuration_error(
            "No OpenWeatherMap key is configured - an admin can add one in Integrations settings.",
            tool_name="get_weather_forecast",
        )

    forecast_url = "https://api.openweathermap.org/data/2.5/forecast"
    params = {"q": location, "appid": api_key, "units": units}

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
        headers={"User-Agent": "AgentFlow-Weather-Tool/1.0"},
    ) as client:
        response = await client.get(forecast_url, params=params)
        if response.status_code != 200:
            _raise_provider_error(
                response.status_code,
                tool_name="get_weather_forecast",
                location=location,
                raw=response.text,
            )

        data = response.json()

        # Process forecast data
        forecasts = []
        daily_summaries = {}

        units_symbol = "°C" if units == "metric" else "°F" if units == "imperial" else "K"

        try:
            for item in data["list"]:
                dt = datetime.fromtimestamp(item["dt"])
                date_key = dt.strftime("%Y-%m-%d")
                wind = _validate_wind_payload(item["wind"], tool_name="get_weather_forecast", location=location)

                forecast_item = {
                    "datetime": dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "temperature": {
                        "temp": item["main"]["temp"],
                        "feels_like": item["main"]["feels_like"],
                        "temp_min": item["main"]["temp_min"],
                        "temp_max": item["main"]["temp_max"],
                        "units": units_symbol,
                    },
                    "conditions": {
                        "main": item["weather"][0]["main"],
                        "description": item["weather"][0]["description"],
                    },
                    "humidity": f"{item['main']['humidity']}%",
                    "precipitation_probability": f"{item.get('pop', 0) * 100:.0f}%",
                    "wind": {
                        "speed": wind.get("speed", 0),
                        "direction": wind.get("deg", 0),
                    },
                }

                forecasts.append(forecast_item)

                # Build daily summary
                if date_key not in daily_summaries:
                    daily_summaries[date_key] = {
                        "date": date_key,
                        "temp_min": item["main"]["temp_min"],
                        "temp_max": item["main"]["temp_max"],
                        "conditions": [],
                        "avg_humidity": 0,
                        "max_precipitation": 0,
                        "count": 0,
                    }

                daily = daily_summaries[date_key]
                daily["temp_min"] = min(daily["temp_min"], item["main"]["temp_min"])
                daily["temp_max"] = max(daily["temp_max"], item["main"]["temp_max"])
                daily["conditions"].append(item["weather"][0]["main"])
                daily["avg_humidity"] += item["main"]["humidity"]
                daily["max_precipitation"] = max(daily["max_precipitation"], item.get("pop", 0) * 100)
                daily["count"] += 1

            # Finalize daily summaries
            for daily in daily_summaries.values():
                daily["avg_humidity"] = round(daily["avg_humidity"] / daily["count"])
                daily["most_common_condition"] = max(set(daily["conditions"]), key=daily["conditions"].count)
                del daily["conditions"], daily["count"]

            return {
                "location": f"{data['city']['name']}, {data['city']['country']}",
                "forecast_period": "5 days, 3-hour intervals",
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "daily_summaries": list(daily_summaries.values()),
                "detailed_forecast": forecasts[:20],  # Limit to first 20 entries (2.5 days) for readability
            }
        except (KeyError, TypeError, IndexError) as exc:
            _raise_provider_payload_error(exc, tool_name="get_weather_forecast", location=location)
