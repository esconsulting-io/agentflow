from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from app.endpoints.execution import _derive_run_status_from_events, _ensure_runtime_call_id_available, _runtime_call_id
from framework.cancellation import ACTIVE_CALLS, deregister_call, register_call

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_runtime_call_id_rejects_invalid_characters():
    with pytest.raises(HTTPException) as exc:
        _runtime_call_id(SimpleNamespace(call_id="bad call id"), "agent")

    assert exc.value.status_code == 422


def test_runtime_call_id_rejects_non_string_values():
    with pytest.raises(HTTPException) as exc:
        _runtime_call_id(SimpleNamespace(call_id=123), "agent")

    assert exc.value.status_code == 422


def test_runtime_call_id_rejects_overlong_values():
    with pytest.raises(HTTPException) as exc:
        _runtime_call_id(SimpleNamespace(call_id="x" * 201), "agent")

    assert exc.value.status_code == 422


def test_runtime_call_id_validates_client_value_but_returns_server_generated():
    """Client-supplied call_ids are accepted-with-validation but never used as
    the runtime cancellation handle. This PR locks the cancellation namespace
    under server control so a malicious client can't collide with another
    in-flight execution. A valid client value passes shape validation; the
    returned id is always server-generated with the requested prefix."""
    result = _runtime_call_id(SimpleNamespace(call_id=" client-call_1 "), "agent")
    assert result.startswith("agent_")
    assert result != "client-call_1"


def test_runtime_call_id_returns_server_generated_when_client_value_absent():
    result = _runtime_call_id(SimpleNamespace(call_id=None), "subagent")
    assert result.startswith("subagent_")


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


def test_derive_run_status_ignores_child_tool_errors():
    status, error_info = _derive_run_status_from_events(
        [
            {"type": "error", "call_id": "tool_call_1", "root_call_id": "root_call"},
            {"type": "end", "call_id": "root_call", "root_call_id": "root_call"},
        ],
        root_call_id="root_call",
    )

    assert status == "completed"
    assert error_info is None


def test_derive_run_status_fails_on_root_error_only():
    status, error_info = _derive_run_status_from_events(
        [{"type": "error", "call_id": "root_call", "root_call_id": "root_call", "content": {"message": "boom"}}],
        root_call_id="root_call",
    )

    assert status == "failed"
    assert error_info is not None


def test_derive_run_status_preserves_explicit_empty_root_error_message():
    status, error_info = _derive_run_status_from_events(
        [
            {
                "type": "error",
                "call_id": "root_call",
                "root_call_id": "root_call",
                "content": {"error_type": "ValueError", "error_message": ""},
            }
        ],
        root_call_id="root_call",
    )

    assert status == "failed"
    assert error_info is not None
    assert error_info["error_message"] == ""
