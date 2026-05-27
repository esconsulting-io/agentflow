from unittest.mock import AsyncMock

import httpx
import pytest

from framework.exceptions import ToolError
from framework.services.execution_service import ExecutionService
from tools.calls import call_state, call_tools
from tools.calls.phone import normalize_phone_number

pytestmark = [pytest.mark.mock_only, pytest.mark.unit]


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, object]) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict[str, object]:
        return self._payload


class _FakeClient:
    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.request_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, *_args, **_kwargs):
        self.request_count += 1
        next_response = self._responses.pop(0)
        if isinstance(next_response, Exception):
            raise next_response
        return next_response


async def test_poll_call_status_retries_after_transient_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_client = _FakeClient(
        [
            httpx.ReadTimeout("temporary timeout"),
            _FakeResponse(200, {"id": "call_123", "status": "ended"}),
        ]
    )

    async def fake_sleep(_seconds: int) -> None:
        return None

    monkeypatch.setattr(call_tools, "_vapi_headers", lambda: {})
    monkeypatch.setattr(call_tools, "POLL_INTERVAL_SECONDS", 1)
    monkeypatch.setattr(call_tools, "POLL_TIMEOUT_SECONDS", 3)
    monkeypatch.setattr(call_tools.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(call_tools.httpx, "AsyncClient", lambda timeout=30.0: fake_client)  # noqa: ARG005

    result = await call_tools._poll_call_status("call_123")

    assert result == {"id": "call_123", "status": "ended"}
    assert fake_client.request_count == 2


async def test_call_state_persists_live_transcript_result_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    update_progress = AsyncMock(return_value=object())
    monkeypatch.setattr(ExecutionService, "update_execution_part_progress", update_progress)

    await call_state.register_call(
        "vapi_live_123",
        phone_number="+14155551234",
        tenant_id="tenant-123",
        user_id="user-123",
        contact_name="Alex",
        objective="Confirm renewal timing",
        tool_call_id="tool_call_123",
        conversation_id="conv_123",
        root_call_id="agent_root_123",
    )
    await call_state.append_transcript(
        "vapi_live_123",
        role="assistant",
        text="Hi Alex, this is Syncly.",
        is_final=True,
    )

    assert update_progress.await_count == 2
    part_id, output_data = update_progress.await_args.args
    assert part_id == "tool_call_123"
    assert output_data["type"] == "tool_result_delta"
    assert output_data["result_type"] == "vapi_call_transcript"
    assert output_data["call_id"] == "vapi_live_123"
    assert output_data["status_path"] == "/api/v1/calls/vapi_live_123"
    assert output_data["transcript_messages"] == [{"role": "assistant", "content": "Hi Alex, this is Syncly."}]


async def test_call_state_ignores_non_terminal_status_after_terminal() -> None:
    await call_state.register_call(
        "vapi_terminal_123",
        phone_number="+14155551234",
        tenant_id="tenant-123",
        user_id="user-123",
        contact_name="Alex",
        objective="Confirm renewal timing",
    )
    await call_state.finalize_call("vapi_terminal_123", ended_reason="customer-ended-call")

    await call_state.update_status("vapi_terminal_123", "in-progress")
    state = await call_state.get_call("vapi_terminal_123")

    assert state is not None
    assert state.status == "ended"
    assert state.to_dict()["live"] is False


async def test_rest_poll_ignores_non_terminal_status_after_terminal() -> None:
    await call_state.register_call(
        "vapi_terminal_rest_123",
        phone_number="+14155551234",
        tenant_id="tenant-123",
        user_id="user-123",
        contact_name="Alex",
        objective="Confirm renewal timing",
    )
    await call_state.finalize_call("vapi_terminal_rest_123", ended_reason="customer-ended-call")

    await call_state.update_from_rest_poll("vapi_terminal_rest_123", {"status": "ringing"})
    state = await call_state.get_call("vapi_terminal_rest_123")

    assert state is not None
    assert state.status == "ended"
    assert state.to_dict()["live"] is False


class TestPhoneNumberHardening:
    """make_call routes the raw phone string through ``normalize_phone_number``
    so outbound Vapi payloads and log lines only ever see strict E.164."""

    def test_normalizes_formatted_international_number(self) -> None:
        assert normalize_phone_number("+1 (415) 555-1234", tool_name="make_call") == "+14155551234"

    def test_normalizes_00_international_prefix(self) -> None:
        assert normalize_phone_number("0044 20 7946 0958", tool_name="make_call") == "+442079460958"

    def test_rejects_non_e164_garbage(self) -> None:
        with pytest.raises(ToolError, match="E.164"):
            normalize_phone_number("call my office", tool_name="make_call")

    def test_rejects_extension(self) -> None:
        with pytest.raises(ToolError, match="extension"):
            normalize_phone_number("+14155551234 ext 99", tool_name="make_call")

    def test_rejects_empty(self) -> None:
        with pytest.raises(ToolError, match="required"):
            normalize_phone_number("   ", tool_name="make_call")

    def test_mask_keeps_only_last_four(self) -> None:
        masked = call_tools._mask_phone_number("+14155559876")
        assert masked == "+***9876"
        assert "415555" not in masked

    def test_mask_short_value_fully_redacted(self) -> None:
        assert call_tools._mask_phone_number("12") == "[redacted]"


def test_make_call_declares_framework_async_control() -> None:
    tool = call_tools.make_call.get()
    schema = tool.input_schema_openai

    assert tool.auth == "service"
    assert tool.supports_async is True
    assert "blocking" in schema["properties"]
    assert "blocking" not in tool.args_schema.model_fields


class TestVapiErrorRedaction:
    def test_phone_and_secret_stripped_from_error_body(self) -> None:
        class _Resp:
            status_code = 400

            def json(self) -> dict[str, object]:
                return {
                    "message": "call to +14155559876 failed",
                    "authorization": "Bearer FAKE-not-a-real-token-001",
                    "customer": {"number": "+14155559876"},
                }

            @property
            def text(self) -> str:
                return "ignored"

        out = call_tools._redacted_vapi_response(_Resp())
        assert "+14155559876" not in out
        assert "4155559876" not in out
        assert "FAKE-not-a-real-token-001" not in out
        assert "[REDACTED]" in out  # secret-bearing key redacted by redact_value

    def test_non_json_body_phone_stripped(self) -> None:
        class _Resp:
            status_code = 500

            def json(self) -> dict[str, object]:
                raise ValueError("not json")

            @property
            def text(self) -> str:
                return "upstream error dialing +442079460958 now"

        out = call_tools._redacted_vapi_response(_Resp())
        assert "+442079460958" not in out
        assert "442079460958" not in out


class TestDurationFromVapiData:
    def test_iso_z_suffix_parsed(self) -> None:
        # Pre-fix call_tools used datetime.fromisoformat directly, which raised
        # on the trailing 'Z' that Vapi emits.
        seconds = call_state.duration_seconds_from_vapi_data(
            {"startedAt": "2026-05-18T10:00:00.000Z", "endedAt": "2026-05-18T10:02:30.000Z"}
        )
        assert seconds == 150

    def test_missing_timestamps_returns_none(self) -> None:
        assert call_state.duration_seconds_from_vapi_data({"startedAt": "2026-05-18T10:00:00Z"}) is None

    def test_negative_duration_clamped_to_zero(self) -> None:
        seconds = call_state.duration_seconds_from_vapi_data(
            {"startedAt": "2026-05-18T10:05:00Z", "endedAt": "2026-05-18T10:00:00Z"}
        )
        assert seconds == 0

    def test_unparseable_timestamp_returns_none(self) -> None:
        assert call_state.duration_seconds_from_vapi_data({"startedAt": "not-a-date", "endedAt": "also-bad"}) is None
