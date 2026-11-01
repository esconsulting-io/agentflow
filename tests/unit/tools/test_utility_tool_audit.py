from __future__ import annotations

import pytest

from framework.exceptions import ToolError, ToolValidationError
from tools.basic import calculator, location, weather
from tools.wiki import wiki_tools

pytestmark = [pytest.mark.unit]


def _schema_branch(schema: dict, field_name: str, schema_type: str) -> dict:
    field = schema["properties"][field_name]
    declared = field.get("type")
    # Optional fields are emitted as ``type: [X, "null"]`` after schema
    # compaction; the constraints stay on the same object.
    if declared == schema_type or (isinstance(declared, list) and schema_type in declared):
        return field
    for branch in field.get("anyOf", []):
        if isinstance(branch, dict) and branch.get("type") == schema_type:
            return branch
    raise AssertionError(f"No {schema_type} schema branch found for {field_name}: {field}")


def test_calculator_schema_and_approval_are_side_effect_free() -> None:
    """Fails when the provider-facing calculator schema stops stating when number2 is required."""
    tool = calculator.calculator.get()

    assert tool.requires_approval() is False
    assert tool.get_tool_definition()["function"]["parameters"] == {
        "type": "object",
        "properties": {
            "number1": {"description": "First number in the calculation", "type": "number"},
            "number2": {
                "type": ["number", "null"],
                "default": None,
                "description": (
                    "Second number in the calculation. "
                    "Required when operator is one of '+', '-', '*', '/', '^'; otherwise omit it or pass null."
                ),
            },
            "operator": {
                "description": (
                    "Operation symbol to perform (+, -, *, /, ^, sqrt)\nNote: Only these exact symbols are supported, "
                    "not words"
                ),
                "enum": ["+", "-", "*", "/", "^", "sqrt"],
                "type": "string",
            },
        },
        "required": ["number1", "operator"],
    }


@pytest.mark.asyncio
async def test_calculator_sqrt_does_not_require_dummy_operand() -> None:
    assert await calculator.calculator(9, operator="sqrt") == "Result: 3"


@pytest.mark.parametrize(
    "arguments",
    [
        # Exact arguments GPT-5.4-mini sent on tenant syncly eval runs (2026-09-27).
        {"number1": 0, "number2": None, "operator": "*"},
        {"number1": 1, "operator": "/"},
        {"number1": 9, "number2": 2, "operator": "sqrt"},
    ],
)
def test_calculator_rejects_inapplicable_second_operand_at_the_tool_boundary(arguments: dict[str, object]) -> None:
    """Fails when a binary operation without number2, or sqrt with one, gets past argument validation."""
    with pytest.raises(ToolValidationError) as exc_info:
        calculator.calculator.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == ["value_error"]


def test_location_schema_does_not_offer_ip_mode() -> None:
    schema = location.get_user_location.get().input_schema_openai

    assert "method" not in schema["properties"]
    assert _schema_branch(schema, "latitude", "number")["minimum"] == -90
    assert _schema_branch(schema, "longitude", "number")["maximum"] == 180


def test_weather_provider_error_is_redacted_and_bounded() -> None:
    raw = "api_key=plaintext-secret " + ("x" * 2000)

    with pytest.raises(ToolError) as exc_info:
        weather._raise_provider_error(500, tool_name="get_current_weather", location="Boston", raw=raw)

    error = exc_info.value
    assert error.error_type == "PROVIDER_ERROR"
    assert error.is_retryable is True
    message = error.message
    assert "plaintext-secret" not in message
    assert "[REDACTED]" in message
    assert len(message) < 700


def test_weather_provider_payload_error_handles_keyerror_without_args() -> None:
    with pytest.raises(ToolError) as exc_info:
        weather._raise_provider_payload_error(KeyError(), tool_name="get_current_weather", location="Boston")

    assert exc_info.value.error_type == "PROVIDER_ERROR"
    assert "(missing field)" in exc_info.value.message


def test_weather_tools_share_default_units() -> None:
    current_schema = weather.get_current_weather.get().input_schema_openai
    forecast_schema = weather.get_weather_forecast.get().input_schema_openai

    assert current_schema["properties"]["units"]["default"] == "imperial"
    assert forecast_schema["properties"]["units"]["default"] == "imperial"


@pytest.mark.asyncio
async def test_weather_rejects_padded_location_before_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_resolve_external_api_key(_provider: str) -> str:
        raise AssertionError("provider key lookup should not run for invalid location")

    monkeypatch.setattr(weather, "resolve_external_api_key", fail_resolve_external_api_key)

    with pytest.raises(ToolError, match="location must not have surrounding whitespace"):
        await weather.get_current_weather(" Boston, Massachusetts ")


class _WeatherResponse:
    status_code = 200
    text = "{}"

    def __init__(self, data: dict) -> None:
        self._data = data

    def json(self) -> dict:
        return self._data


class _WeatherClient:
    def __init__(self, response: _WeatherResponse, **_kwargs) -> None:
        self._response = response

    async def __aenter__(self) -> _WeatherClient:
        return self

    async def __aexit__(self, *_args) -> None:
        return None

    async def get(self, *_args, **_kwargs) -> _WeatherResponse:
        return self._response


@pytest.mark.parametrize(
    ("arguments", "error_type"),
    [
        # Exact arguments GPT-5.4-mini sent on tenant syncly eval runs (2026-09-27) before giving up.
        ({"action": "read", "path": "projects/launch.md", "limit": 20, "query": "/", "cursor": "/"}, "value_error"),
        ({"action": "read", "cursor": "next-page"}, "value_error"),
        ({"action": "search"}, "value_error"),
        ({"action": "search", "query": "   "}, "string_pattern_mismatch"),
    ],
)
def test_load_wiki_rejects_inapplicable_arguments_at_the_tool_boundary(
    arguments: dict[str, object], error_type: str
) -> None:
    """Fails when search/list-only or missing load_wiki arguments pass validation.

    Mocked eval-environment tools never run the tool body, so this boundary is the only enforcement there.
    """
    with pytest.raises(ToolValidationError) as exc_info:
        wiki_tools.load_wiki.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == [error_type]


def test_load_wiki_accepts_null_placeholders_for_inapplicable_arguments() -> None:
    arguments = {"action": "read", "path": "projects/launch.md", "limit": None, "query": None, "cursor": None}

    assert wiki_tools.load_wiki.get().validate_parameters(arguments) == arguments
