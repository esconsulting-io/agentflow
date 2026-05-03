from unittest.mock import AsyncMock

import httpx
import pytest

from framework.services.execution_service import ExecutionService
from tools.calls import call_state, call_tools

pytestmark = [pytest.mark.mock_only, pytest.mark.unit, pytest.mark.asyncio]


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
    assert output_data["transcript_messages"] == [{"role": "assistant", "content": "Hi Alex, this is Syncly."}]
