"""Configuration errors of the OpenWeather tools executed through ``Tool.run``.

Each case runs against the session tenant database, which stores no OpenWeather key; the platform key comes from
``OPENWEATHER_API_KEY``. OpenWeather is replayed at the HTTP transport layer with ``httpx.MockTransport``.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest

from framework.database.connection import tenant_context
from framework.models.executable import Event, EventType
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory
from tools.basic.weather import get_current_weather, get_weather_forecast

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]

_USER_ID = canonical_test_user_id("weather-integration")


async def _run(tool: Any, arguments: dict[str, Any]) -> list[Event]:
    tenant = os.environ["TENANT"]
    async with tenant_context(tenant):
        runtime = build_tool_runtime_context(
            call_id=RealTestDataFactory.create_unique_id("weather-call"),
            tenant_id=tenant,
            user_id=_USER_ID,
            agent_id="MainAgent",
        )
        return [event async for event in tool.get().run(arguments, runtime=runtime)]


def _error(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    return errors[0]


@pytest.mark.parametrize("tool", [get_current_weather, get_weather_forecast])
async def test_weather_without_a_key_names_the_openweather_integration(
    tool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a missing key points at an environment variable, retries, or omits the integration to set up."""
    monkeypatch.delenv("OPENWEATHER_API_KEY", raising=False)

    error = _error(await _run(tool, {"location": "Boston, Massachusetts, US"}))

    assert (error["error_type"], error["retryable"], error["error_category"], error["error_message"]) == (
        "CONFIGURATION_ERROR",
        False,
        "tool_configuration",
        "No OpenWeatherMap key is configured - an admin can add one in Integrations settings.",
    )
    assert error["error_info"]["details"] == {
        "integration_id": "openweather",
        "integration_display_name": "OpenWeather",
    }


async def test_weather_with_a_rejected_key_names_the_openweather_integration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a 401 is retried or reported without the integration an admin must update."""
    monkeypatch.setenv("OPENWEATHER_API_KEY", "platform-weather-key")
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(401, json={"cod": 401, "message": "Invalid API key."})

    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(handle), **kwargs)
    )

    error = _error(await _run(get_current_weather, {"location": "Boston, Massachusetts, US"}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "CONFIGURATION_ERROR",
        False,
        "OpenWeatherMap rejected the configured key - an admin can update it in Integrations settings.",
    )
    assert error["error_info"]["tool_display_name"] == "Get Current Weather"
    assert error["error_info"]["details"] == {
        "integration_id": "openweather",
        "integration_display_name": "OpenWeather",
    }
    assert len(requests) == 1
