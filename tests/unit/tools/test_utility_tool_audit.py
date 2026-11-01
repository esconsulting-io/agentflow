from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from requests import Session
from youtube_transcript_api import TranscriptsDisabled

from framework.exceptions import ToolError, ToolValidationError
from framework.tools import result_summarizers
from tools.basic import calculator, file_operations, location, text_to_structured_data, weather
from tools.youtube import client_singleton, youtube_tools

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


@pytest.mark.parametrize(
    ("tool_func", "response_payload"),
    [
        (
            weather.get_current_weather,
            {
                "name": "Boston",
                "sys": {"country": "US"},
                "main": {
                    "temp": 70,
                    "feels_like": 70,
                    "temp_min": 68,
                    "temp_max": 72,
                    "humidity": 55,
                    "pressure": 1010,
                },
                "weather": [{"main": "Clouds", "description": "cloudy"}],
                "wind": None,
            },
        ),
        (
            weather.get_weather_forecast,
            {
                "city": {"name": "Boston", "country": "US"},
                "list": [
                    {
                        "dt": 1_700_000_000,
                        "weather": [{"main": "Clouds", "description": "cloudy"}],
                        "wind": {},
                    }
                ],
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_weather_missing_provider_field_raises_tool_error(
    monkeypatch: pytest.MonkeyPatch,
    tool_func,
    response_payload: dict,
) -> None:
    async def fake_resolve_external_api_key(_provider: str) -> str:
        return "openweather-key"

    def fake_async_client(**_kwargs) -> _WeatherClient:
        return _WeatherClient(_WeatherResponse(response_payload))

    monkeypatch.setattr(weather, "resolve_external_api_key", fake_resolve_external_api_key)
    monkeypatch.setattr(weather.httpx, "AsyncClient", fake_async_client)

    with pytest.raises(ToolError) as exc_info:
        await tool_func("Boston, Massachusetts")

    error = exc_info.value
    assert error.error_type == "PROVIDER_ERROR"
    assert error.is_retryable is True
    assert "incomplete response" in error.message
    assert "'main'" not in error.message


def test_youtube_tool_schemas_expose_bounds() -> None:
    search_schema = youtube_tools.search_youtube_videos.get().input_schema_openai
    assert search_schema["properties"]["query"]["maxLength"] == youtube_tools.MAX_YOUTUBE_QUERY_CHARS
    assert search_schema["properties"]["max_results"]["maximum"] == youtube_tools.MAX_YOUTUBE_RESULTS

    list_schema = youtube_tools.list_youtube_videos.get().input_schema_openai
    assert _schema_branch(list_schema, "video_ids", "array")["maxItems"] == youtube_tools.MAX_YOUTUBE_VIDEO_IDS

    transcript_schema = youtube_tools.get_youtube_transcript.get().input_schema_openai
    assert transcript_schema["properties"]["video_url_or_id"]["maxLength"] == youtube_tools.MAX_YOUTUBE_VIDEO_REF_CHARS
    assert transcript_schema["properties"]["max_chars"]["maximum"] == youtube_tools.MAX_YOUTUBE_TRANSCRIPT_CHARS
    assert (
        _schema_branch(transcript_schema, "languages", "array")["maxItems"] == youtube_tools.MAX_YOUTUBE_LANGUAGE_CODES
    )


@pytest.mark.asyncio
async def test_youtube_video_ids_validate_before_client(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_get_youtube_client():
        raise AssertionError("client should not be initialized for invalid IDs")

    monkeypatch.setattr(youtube_tools, "get_youtube_client", fail_get_youtube_client)

    with pytest.raises(ToolError, match="video_ids must contain valid"):
        await youtube_tools.list_youtube_videos(["not-a-video-id"])
    with pytest.raises(ToolError, match="valid 11-character"):
        await youtube_tools.list_youtube_videos(["  "])
    with pytest.raises(ToolError, match="valid 11-character"):
        await youtube_tools.list_youtube_videos([" dQw4w9WgXcQ "])
    with pytest.raises(ToolError, match="duplicate video ID"):
        await youtube_tools.list_youtube_videos(["dQw4w9WgXcQ", "dQw4w9WgXcQ"])


@pytest.mark.asyncio
async def test_youtube_search_validates_order_before_client(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_get_youtube_client():
        raise AssertionError("client should not be initialized for invalid order")

    monkeypatch.setattr(youtube_tools, "get_youtube_client", fail_get_youtube_client)

    with pytest.raises(ToolError, match="order must be one of"):
        await youtube_tools.search_youtube_videos("agentflow", order="popular")
    with pytest.raises(ToolError, match="query must not have surrounding whitespace"):
        await youtube_tools.search_youtube_videos(" agentflow ")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ?si=abc", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://music.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ],
)
def test_youtube_transcript_extracts_video_id(value: str, expected: str) -> None:
    assert youtube_tools._extract_video_id(value) == expected


@pytest.mark.asyncio
async def test_youtube_transcript_fetches_bounded_timestamped_text(monkeypatch: pytest.MonkeyPatch) -> None:
    class Fetched:
        language = "English"
        language_code = "en"
        is_generated = False

        def __len__(self) -> int:
            return 2

        def to_raw_data(self) -> list[dict]:
            return [
                {"text": " hello\nworld ", "start": 0.0, "duration": 1.0},
                {"text": "second segment", "start": 62.3, "duration": 2.0},
            ]

    def fake_fetch(video_id: str, languages: list[str]) -> Fetched:
        assert video_id == "dQw4w9WgXcQ"
        assert languages == ["en", "es"]
        return Fetched()

    monkeypatch.setattr(youtube_tools, "_fetch_transcript_sync", fake_fetch)

    result = await youtube_tools.get_youtube_transcript(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        languages=["en", "es"],
        max_chars=1000,
    )

    assert result["videoId"] == "dQw4w9WgXcQ"
    assert result["language_code"] == "en"
    assert result["transcript"] == "[00:00] hello world\n[01:02] second segment"
    assert result["truncated"] is False


@pytest.mark.asyncio
async def test_youtube_transcript_validates_before_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_fetch(_video_id: str, _languages: list[str]):
        raise AssertionError("transcript fetch should not run for invalid input")

    monkeypatch.setattr(youtube_tools, "_fetch_transcript_sync", fail_fetch)

    with pytest.raises(ToolError, match="valid YouTube video URL"):
        await youtube_tools.get_youtube_transcript("https://example.com/watch?v=dQw4w9WgXcQ")
    with pytest.raises(ToolError, match="must not have surrounding whitespace"):
        await youtube_tools.get_youtube_transcript(" dQw4w9WgXcQ ")
    with pytest.raises(ToolError, match="valid language codes"):
        await youtube_tools.get_youtube_transcript("dQw4w9WgXcQ", languages=["not a code"])
    with pytest.raises(ToolError, match="valid language codes"):
        await youtube_tools.get_youtube_transcript("dQw4w9WgXcQ", languages=[" en "])
    with pytest.raises(ToolError, match="duplicate language code"):
        await youtube_tools.get_youtube_transcript("dQw4w9WgXcQ", languages=["en", "en"])
    with pytest.raises(ToolError, match="max_chars must be"):
        await youtube_tools.get_youtube_transcript("dQw4w9WgXcQ", max_chars=999)


@pytest.mark.asyncio
async def test_youtube_transcript_unavailable_error_is_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_fetch(_video_id: str, _languages: list[str]):
        raise TranscriptsDisabled("dQw4w9WgXcQ")

    monkeypatch.setattr(youtube_tools, "_fetch_transcript_sync", fake_fetch)

    with pytest.raises(ToolError) as exc_info:
        await youtube_tools.get_youtube_transcript("dQw4w9WgXcQ")

    assert exc_info.value.error_type == "YOUTUBE_TRANSCRIPT_UNAVAILABLE"
    assert exc_info.value.is_retryable is False


@pytest.mark.asyncio
async def test_youtube_transcript_timeout_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow_to_thread(*_args, **_kwargs):
        await asyncio.sleep(0.01)

    monkeypatch.setattr(youtube_tools.asyncio, "to_thread", slow_to_thread)
    monkeypatch.setattr(youtube_tools, "YOUTUBE_TRANSCRIPT_TIMEOUT_SECONDS", 0.001)

    with pytest.raises(ToolError) as exc_info:
        await youtube_tools.get_youtube_transcript("dQw4w9WgXcQ")

    assert exc_info.value.error_type == "YOUTUBE_TRANSCRIPT_TIMEOUT"
    assert exc_info.value.is_retryable is True


@pytest.mark.asyncio
async def test_youtube_transcript_requests_timeout_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    def timeout_fetch(_video_id: str, _languages: list[str]):
        raise youtube_tools.RequestsTimeout("timed out")

    monkeypatch.setattr(youtube_tools, "_fetch_transcript_sync", timeout_fetch)

    with pytest.raises(ToolError) as exc_info:
        await youtube_tools.get_youtube_transcript("dQw4w9WgXcQ")

    assert exc_info.value.error_type == "YOUTUBE_TRANSCRIPT_TIMEOUT"
    assert exc_info.value.is_retryable is True


def test_youtube_transcript_session_sets_http_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_request(self, method: str, url: str, **kwargs) -> object:
        captured["timeout"] = kwargs.get("timeout")
        return object()

    monkeypatch.setattr(Session, "request", fake_request)

    youtube_tools._TranscriptTimeoutSession().request("GET", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    assert captured["timeout"] == youtube_tools.YOUTUBE_TRANSCRIPT_HTTP_TIMEOUT_SECONDS


def test_youtube_transcript_cache_summary_is_registered() -> None:
    config = result_summarizers._REGISTRY["get_youtube_transcript"]
    summary = config.summarizer(
        {
            "videoId": "dQw4w9WgXcQ",
            "language": "English",
            "language_code": "en",
            "is_generated": False,
            "requested_languages": ["en"],
            "transcript": "x" * 1300,
            "truncated": True,
            "character_count": 1300,
            "segment_count": 10,
        }
    )

    assert config.items_key == "transcript"
    assert summary["videoId"] == "dQw4w9WgXcQ"
    assert summary["transcript_truncated"] is True
    assert summary["preview"].endswith("... [truncated]")


@pytest.mark.asyncio
async def test_youtube_http_error_redacts_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "key=AIza" in str(request.url)
        return httpx.Response(403, request=request, text="authorization: Bearer secret-token-value")

    async def fake_resolve_external_api_key(_provider: str) -> str:
        return "AIza" + ("a" * 35)

    monkeypatch.setattr(client_singleton, "resolve_external_api_key", fake_resolve_external_api_key)

    client = client_singleton.YouTubeClient()
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        base_url=client.BASE_URL,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(ToolError) as exc_info:
            await client.search_videos("agentflow", max_results=1)
    finally:
        await client.close()

    assert "AIza" not in str(exc_info.value)
    assert "secret-token-value" not in str(exc_info.value.details)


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
