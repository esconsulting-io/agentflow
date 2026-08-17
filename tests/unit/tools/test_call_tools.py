import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from framework.context.tool_context import clear_context
from framework.exceptions import ToolError
from framework.models.executable import EventMetadata, EventType, ExecutionContext
from framework.services.execution_service import ExecutionService
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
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
    monkeypatch.setattr(
        call_tools,
        "httpx",
        SimpleNamespace(AsyncClient=lambda timeout=30.0: fake_client, HTTPError=httpx.HTTPError),  # noqa: ARG005
    )

    result = await call_tools._poll_call_status("call_123")

    assert result == {"id": "call_123", "status": "ended"}
    assert fake_client.request_count == 2


def test_extract_result_includes_structured_transcript_messages() -> None:
    call_data = {
        "id": "call_abc",
        "endedReason": "customer-ended-call",
        "transcript": "assistant: Hi there\nuser: Hello",
        "summary": "Caller said hello.",
        "recordingUrl": "https://recordings.example/call_abc.mp3",
        "startedAt": "2026-05-01T12:00:00Z",
        "endedAt": "2026-05-01T12:00:42Z",
        "messages": [
            {"role": "system", "content": "You are an assistant."},
            {"role": "assistant", "content": "Hi there"},
            {"role": "user", "content": "Hello"},
        ],
    }

    result = call_tools._extract_result(call_data)

    assert result["status"] == "completed"
    assert result["recording_url"] == "https://recordings.example/call_abc.mp3"
    assert result["summary"] == "Caller said hello."
    assert result["duration_seconds"] == 42
    # Structured, chronological, role-labeled, no embedded "role:" prefix; system dropped.
    assert result["transcript_messages"] == [
        {"role": "assistant", "content": "Hi there"},
        {"role": "user", "content": "Hello"},
    ]
    # Joined string transcript preserved for the LLM consumer.
    assert result["transcript"] == "assistant: Hi there\nuser: Hello"


def test_fill_result_from_state_backfills_structured_transcript() -> None:
    state = call_state.VapiCallState(
        vapi_call_id="call_state_1",
        status="ended",
        phone_number="+14155551234",
        tenant_id="tenant-1",
        user_id=canonical_test_user_id("user-1"),
        contact_name="Alex",
        objective="Confirm renewal",
        transcript_messages=[
            {"role": "assistant", "content": "Hi Alex"},
            {"role": "user", "content": "Hi"},
        ],
        summary="Short chat.",
        recording_url="https://recordings.example/call_state_1.mp3",
        duration_seconds=12,
    )
    # REST call_data carried no messages, so the result starts without structure.
    result = call_tools._extract_result({"id": "call_state_1", "endedReason": "customer-ended-call"})
    assert result["transcript_messages"] == []

    filled = call_tools._fill_result_from_state(result, state)

    assert filled["transcript_messages"] == [
        {"role": "assistant", "content": "Hi Alex"},
        {"role": "user", "content": "Hi"},
    ]
    assert filled["phone_number"] == "+14155551234"
    assert filled["contact_name"] == "Alex"
    assert filled["recording_url"] == "https://recordings.example/call_state_1.mp3"
    assert filled["summary"] == "Short chat."
    assert filled["duration_seconds"] == 12


def test_join_transcript_skips_empty_content() -> None:
    messages = [
        {"role": "assistant", "content": "Hi there"},
        {"role": "user", "content": ""},
        {"role": "assistant", "content": "   "},
        {"role": "user", "content": "Hello"},
    ]
    assert call_state.join_transcript(messages) == "assistant: Hi there\nuser: Hello"


def test_normalized_messages_drops_empty_content_turns() -> None:
    messages = [
        {"role": "assistant", "content": "Hi there"},
        {"role": "user", "content": ""},
        {"role": "assistant", "content": "   "},
        {"role": "user", "content": "Hello"},
    ]
    assert call_state.normalized_messages(messages) == [
        {"role": "assistant", "content": "Hi there"},
        {"role": "user", "content": "Hello"},
    ]


def test_extract_result_string_and_structured_transcript_agree() -> None:
    call_data = {
        "id": "call_agree",
        "endedReason": "customer-ended-call",
        "messages": [
            {"role": "system", "content": "You are an assistant."},
            {"role": "assistant", "content": "Hi there"},
            {"role": "user", "content": ""},
            {"role": "assistant", "content": "   "},
            {"role": "user", "content": "Hello"},
        ],
    }

    result = call_tools._extract_result(call_data)
    # Empty-content turns dropped from the structured list.
    assert result["transcript_messages"] == [
        {"role": "assistant", "content": "Hi there"},
        {"role": "user", "content": "Hello"},
    ]
    # The joined string (backfilled from state) agrees turn-for-turn with the structured list.
    state = call_state.VapiCallState(
        vapi_call_id="call_agree",
        status="ended",
        phone_number="+14155551234",
        tenant_id="tenant-1",
        user_id=canonical_test_user_id("user-1"),
        contact_name=None,
        objective="Agree",
        transcript_messages=result["transcript_messages"],
    )
    filled = call_tools._fill_result_from_state({"transcript_messages": [], "transcript": ""}, state)
    # (a) The structured list carries no empty-content turns...
    assert all(str(m["content"]).strip() for m in result["transcript_messages"])
    # (b) ...and the joined string renders exactly one line per structured turn.
    assert filled["transcript"] == call_state.join_transcript(result["transcript_messages"])
    assert filled["transcript"].count("\n") == len(result["transcript_messages"]) - 1


async def test_call_state_persists_live_transcript_result_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    update_progress = AsyncMock(return_value=object())
    monkeypatch.setattr(ExecutionService, "update_execution_part_progress", update_progress)

    await call_state.register_call(
        "vapi_live_123",
        phone_number="+14155551234",
        tenant_id="tenant-123",
        user_id=canonical_test_user_id("user-123"),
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


async def test_append_transcript_skips_empty_final_turn() -> None:
    await call_state.register_call(
        "vapi_empty_final_123",
        phone_number="+14155551234",
        tenant_id="tenant-123",
        user_id=canonical_test_user_id("user-123"),
        contact_name="Alex",
        objective="Confirm renewal timing",
    )
    await call_state.append_transcript("vapi_empty_final_123", role="assistant", text="Hi Alex", is_final=True)
    await call_state.append_transcript("vapi_empty_final_123", role="user", text="   ", is_final=True)
    await call_state.append_transcript("vapi_empty_final_123", role="assistant", text="", is_final=True)

    refreshed = await call_state.get_call("vapi_empty_final_123")
    assert refreshed is not None
    assert refreshed.transcript_messages == [{"role": "assistant", "content": "Hi Alex"}]
    # Structured turns and the joined string must agree: empties are dropped from both.
    assert call_state.join_transcript(refreshed.transcript_messages) == "assistant: Hi Alex"


async def test_call_state_ignores_non_terminal_status_after_terminal() -> None:
    await call_state.register_call(
        "vapi_terminal_123",
        phone_number="+14155551234",
        tenant_id="tenant-123",
        user_id=canonical_test_user_id("user-123"),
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
        user_id=canonical_test_user_id("user-123"),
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
    so outbound Vapi payloads only ever see strict E.164."""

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


def test_make_call_declares_framework_async_control() -> None:
    tool = call_tools.make_call.get()
    schema = tool.input_schema_openai

    assert tool.auth == "service"
    assert tool.supports_async is True
    assert [phrase.phase for phrase in tool.progress_updates] == [
        "starting",
        "dialing",
        "waiting",
        "monitoring",
        "finishing",
    ]
    assert [phrase.status for phrase in tool.progress_updates] == [
        "Starting the call...",
        "Dialing the contact...",
        "Waiting for pickup...",
        "Monitoring the conversation...",
        "Waiting for the call to finish...",
    ]
    assert tool.progress_update_interval_seconds == call_tools._CALL_PROGRESS_UPDATE_INTERVAL_SECONDS
    assert len(call_tools._CALL_PROGRESS_UPDATES) >= 2
    assert call_tools._CALL_PROGRESS_FULL_SEQUENCE_MIN_SECONDS == 40.0
    assert "blocking" in schema["properties"]
    assert "blocking" not in tool.args_schema.model_fields
    assert "runtime" not in schema["properties"]
    assert "call_id" not in schema["properties"]
    assert "conversation_id" not in schema["properties"]
    assert "root_call_id" not in schema["properties"]
    assert schema["properties"]["phone_number"]["pattern"] == call_tools.E164_PHONE_PATTERN
    assert schema["properties"]["objective"]["maxLength"] == call_tools.MAX_CALL_OBJECTIVE_CHARS
    # Optional strings are emitted as ``type: ["string", "null"]`` with their
    # bounds on the same object, not as ``anyOf`` branches.
    context_schema = schema["properties"]["context"]
    first_message_schema = schema["properties"]["first_message"]
    assert "string" in context_schema["type"]
    assert "string" in first_message_schema["type"]
    assert context_schema["maxLength"] == call_tools.MAX_CALL_CONTEXT_CHARS
    assert first_message_schema["maxLength"] == call_tools.MAX_CALL_FIRST_MESSAGE_CHARS


async def test_make_call_framework_progress_sequence_streams_each_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = call_tools.make_call.get()
    poll_started = asyncio.Event()
    release_poll = asyncio.Event()

    async def initiate_call(*_args, **_kwargs) -> dict[str, str]:
        return {"id": "vapi_progress_123"}

    async def poll_call_status(_call_id: str) -> dict[str, object]:
        poll_started.set()
        await release_poll.wait()
        return {"id": "vapi_progress_123", "status": "ended", "endedReason": "customer-ended-call"}

    monkeypatch.setattr(call_tools, "_initiate_call", initiate_call)
    monkeypatch.setattr(call_tools, "_poll_call_status", poll_call_status)
    monkeypatch.setattr(tool, "progress_update_interval_seconds", 0.01)
    monkeypatch.setattr(tool, "randomize_progress", False)
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-123", user_id=canonical_test_user_id("user-123"))

    context = ExecutionContext(
        call_id="tool-call-123",
        parent_call_id="parent-123",
        root_call_id="parent-123",
        stream=True,
        verbose=True,
        metadata=EventMetadata(display_name="Make Call"),
    )
    events = []

    async def drain() -> None:
        async for event in tool._do(
            input='{"phone_number":"+14155551234","objective":"Confirm renewal timing"}',
            context=context,
            approval_config_override=None,
            runtime=build_tool_runtime_context(
                call_id=context.call_id,
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
            ),
        ):
            events.append(event)

    def progress_phase_count() -> int:
        return sum(
            event.type == EventType.DELTA
            and isinstance(event.content, dict)
            and event.content.get("type") == "tool_progress"
            for event in events
        )

    async def wait_for_all_progress_phases() -> None:
        while progress_phase_count() < len(call_tools._CALL_PROGRESS_UPDATES):
            await asyncio.sleep(0.005)

    try:
        task = asyncio.create_task(drain())
        await asyncio.wait_for(poll_started.wait(), timeout=1)
        await asyncio.wait_for(wait_for_all_progress_phases(), timeout=1)
        release_poll.set()
        await asyncio.wait_for(task, timeout=1)
    finally:
        release_poll.set()
        clear_context()

    progress_phases = [
        event.content["phase"]
        for event in events
        if event.type == EventType.DELTA
        and isinstance(event.content, dict)
        and event.content.get("type") == "tool_progress"
    ]

    assert progress_phases[:5] == ["starting", "dialing", "waiting", "monitoring", "finishing"]


def test_make_call_schema_rejects_malformed_phone_number() -> None:
    for phone_number in ("415-555-1234", "+12345"):
        with pytest.raises(ToolError, match="String should match pattern"):
            call_tools.make_call.get().validate_parameters(
                {"phone_number": phone_number, "objective": "Confirm renewal timing"}
            )


async def test_make_call_uses_framework_call_id_for_live_state(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    update_progress = AsyncMock(return_value=object())
    log_info = MagicMock()

    async def fake_initiate_call(*_args, **_kwargs) -> dict[str, object]:
        return {"id": "vapi_call_hidden_ids", "status": "queued"}

    async def fake_poll_call_status(call_id: str) -> dict[str, object]:
        captured["polled_call_id"] = call_id
        return {"id": call_id, "endedReason": "customer-ended-call", "transcript": "assistant: Hello"}

    set_full_context_fixture(bearer_token=None, tenant_id="tenant-123", user_id=canonical_test_user_id("user-123"))
    monkeypatch.setattr(call_tools, "_initiate_call", fake_initiate_call)
    monkeypatch.setattr(call_tools, "_poll_call_status", fake_poll_call_status)
    monkeypatch.setattr(ExecutionService, "update_execution_part_progress", update_progress)
    monkeypatch.setattr(call_tools.logger, "info", log_info)

    try:
        result = await call_tools.make_call(
            phone_number="+14155551234",
            objective="Confirm renewal timing",
            runtime=build_tool_runtime_context(
                call_id="framework_tool_call_123",
                conversation_id="conversation_123",
                root_call_id="root_call_123",
            ),
        )
        state = await call_state.get_call("vapi_call_hidden_ids")
        await call_state.append_transcript(
            "vapi_call_hidden_ids",
            role="assistant",
            text="Hello from the live call",
            is_final=True,
        )
    finally:
        clear_context()
        call_state._store.pop("vapi_call_hidden_ids", None)

    assert result["call_id"] == "vapi_call_hidden_ids"
    assert captured["polled_call_id"] == "vapi_call_hidden_ids"
    assert state is not None
    assert state.tool_call_id == "framework_tool_call_123"
    assert state.conversation_id == "conversation_123"
    assert state.root_call_id == "root_call_123"
    part_id, output_data = update_progress.await_args.args
    assert part_id == "framework_tool_call_123"
    assert output_data["type"] == "tool_result_delta"
    assert output_data["call_id"] == "vapi_call_hidden_ids"
    assert output_data["status_path"] == "/api/v1/calls/vapi_call_hidden_ids"
    initiating_log = next(
        call for call in log_info.call_args_list if call.kwargs.get("event") == "voice.call.initiating"
    )
    assert initiating_log.args == ("Initiating voice call",)
    assert "+14155551234" not in repr(initiating_log)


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
