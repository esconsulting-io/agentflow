import httpx
import pytest

from tools.calls import call_tools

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
