from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from app.endpoints.execution import (
    _direct_tool_idempotency_key,
    _ensure_runtime_call_id_available,
    _http_exception_error_info,
    _http_exception_message,
)
from app.endpoints.shared import BaseAgentRequest, ToolCallRequest
from framework.cancellation import ACTIVE_CALLS, deregister_call, register_call

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _base_agent_request(*, call_id: object = None) -> BaseAgentRequest:
    return BaseAgentRequest(message="hello", message_id="message_1", call_id=call_id)


def test_agent_request_call_id_rejects_invalid_characters():
    with pytest.raises(ValidationError):
        _base_agent_request(call_id="bad call id")


def test_agent_request_call_id_rejects_non_string_values():
    with pytest.raises(ValidationError):
        _base_agent_request(call_id=123)


def test_agent_request_call_id_rejects_overlong_values():
    with pytest.raises(ValidationError):
        _base_agent_request(call_id="x" * 201)


def test_agent_request_call_id_accepts_exact_client_value():
    """Client-supplied call_ids are accepted-with-validation but never used as
    the runtime cancellation handle. Runtime code always generates a server
    call_id with ``build_call_id(...)``."""
    request = _base_agent_request(call_id="client-call_1")
    assert request.call_id == "client-call_1"


def test_agent_request_call_id_rejects_whitespace_repair():
    with pytest.raises(ValidationError):
        _base_agent_request(call_id=" client-call_1 ")


def test_agent_request_call_id_allows_absent_value():
    request = _base_agent_request(call_id=None)
    assert request.call_id is None


def test_direct_tool_idempotency_key_uses_exact_header_value():
    request = ToolCallRequest(arguments={}, stream=False)

    assert _direct_tool_idempotency_key(request, "idem-1") == "idem-1"


def test_direct_tool_idempotency_key_rejects_whitespace_repair():
    request = ToolCallRequest(arguments={}, stream=False)

    with pytest.raises(HTTPException) as exc:
        _direct_tool_idempotency_key(request, " idem-1 ")

    assert exc.value.status_code == 422


def test_http_exception_message_preserves_explicit_empty_detail():
    exc = HTTPException(status_code=403, detail="")

    assert _http_exception_message(exc) == ""
    error_info = _http_exception_error_info(exc, request_id="agent_123")
    assert error_info["error_message"] == ""
    assert error_info["error_category"] == "access_denied"
    assert error_info["request_id"] == "agent_123"


@pytest.mark.asyncio
async def test_ensure_runtime_call_id_available_rejects_active_call():
    ACTIVE_CALLS.clear()
    await register_call("client-call_1")
    try:
        with pytest.raises(HTTPException) as exc:
            await _ensure_runtime_call_id_available("client-call_1")
        assert exc.value.status_code == 409
    finally:
        await deregister_call("client-call_1")
        ACTIVE_CALLS.clear()
