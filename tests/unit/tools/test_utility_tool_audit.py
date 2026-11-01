from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.exceptions import ToolError, ToolValidationError
from tools.basic import calculator, file_operations, location, text_to_structured_data, weather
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


def test_file_tool_schemas_expose_bounds_and_write_requires_approval() -> None:
    assert file_operations.write_file.get().requires_approval() is True
    assert file_operations.edit_file.get().requires_approval() is True

    write_schema = file_operations.write_file.get().input_schema_openai
    assert write_schema["required"] == ["path", "content"]
    assert "operation" not in write_schema["properties"]
    assert "old_text" not in write_schema["properties"]
    assert "new_text" not in write_schema["properties"]
    assert write_schema["properties"]["content"]["maxLength"] == file_operations.MAX_FILE_WRITE_CHARS

    edit_schema = file_operations.edit_file.get().input_schema_openai
    assert edit_schema["required"] == ["path", "old_text", "new_text"]
    assert "operation" not in edit_schema["properties"]
    assert edit_schema["properties"]["old_text"]["maxLength"] == file_operations.MAX_FILE_WRITE_CHARS
    assert edit_schema["properties"]["new_text"]["maxLength"] == file_operations.MAX_FILE_WRITE_CHARS

    read_schema = file_operations.read_file.get().input_schema_openai
    assert read_schema["properties"]["path"]["maxLength"] == file_operations.MAX_FILE_PATH_CHARS
    assert read_schema["properties"]["max_lines"]["maximum"] == file_operations.MAX_FILE_MAX_LINES

    kb_read_schema = file_operations.read_kb_document.get().input_schema_openai
    assert kb_read_schema["required"] == ["source"]
    assert "path" not in kb_read_schema["properties"]
    assert kb_read_schema["properties"]["source"]["maxLength"] == file_operations.MAX_KB_SOURCE_URI_CHARS

    search_schema = file_operations.search_attachments.get().input_schema_openai
    assert search_schema["properties"]["limit"]["maximum"] == file_operations.MAX_ATTACHMENT_SEARCH_LIMIT
    assert search_schema["properties"]["query"]["maxLength"] == file_operations.MAX_ATTACHMENT_SEARCH_CHARS

    directory_schema = file_operations.list_directory.get().input_schema_openai
    assert "*.yaml" in directory_schema["properties"]["pattern"]["enum"]


@pytest.mark.asyncio
async def test_search_attachments_rejects_invalid_limit_before_search(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_search_attachment_files(**_kwargs):
        raise AssertionError("search_attachment_files should not run for invalid limits")

    monkeypatch.setattr(file_operations, "search_attachment_files", fail_search_attachment_files)

    with pytest.raises(ToolError, match="limit must be"):
        await file_operations.search_attachments(limit=0)
    with pytest.raises(ToolError, match="limit must be"):
        await file_operations.search_attachments(limit=file_operations.MAX_ATTACHMENT_SEARCH_LIMIT + 1)


@pytest.mark.asyncio
async def test_file_tools_reject_padded_structured_inputs() -> None:
    with pytest.raises(ToolError, match="path must not have surrounding whitespace"):
        await file_operations.read_file(" notes.txt ")
    with pytest.raises(ToolError, match="directory must not have surrounding whitespace"):
        await file_operations.list_directory(" . ")
    with pytest.raises(ToolError, match="path must not have surrounding whitespace"):
        await file_operations.write_file(" notes.txt ", "hello")
    with pytest.raises(ToolError, match="path must not have surrounding whitespace"):
        await file_operations.edit_file(" notes.txt ", "hello", "hi")
    with pytest.raises(ToolError, match="query must not have surrounding whitespace"):
        await file_operations.search_attachments(query=" sales ")
    with pytest.raises(ToolError, match="attachment_conversation_id must not have surrounding whitespace"):
        await file_operations.search_attachments(attachment_conversation_id=" conv-123 ")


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


@pytest.mark.asyncio
async def test_text_to_structured_data_validation_and_json_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeLlm:
        async def create_chat_completion(self, **kwargs):
            assert kwargs["response_format"] == {"type": "json_object"}
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="not json"))],
            )

    monkeypatch.setattr(text_to_structured_data.ServiceRegistry, "get", lambda *_args, **_kwargs: FakeLlm())

    with pytest.raises(ToolError, match="invalid JSON"):
        await text_to_structured_data.convert_text_to_structured_data(
            input_text="The account renewed on Friday.",
            description_of_fields_and_attributes="Return renewal status.",
        )
    with pytest.raises(ToolError, match="input_text cannot exceed"):
        await text_to_structured_data.convert_text_to_structured_data(
            input_text="x" * (text_to_structured_data.MAX_STRUCTURED_INPUT_CHARS + 1),
            description_of_fields_and_attributes="Return fields.",
        )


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
