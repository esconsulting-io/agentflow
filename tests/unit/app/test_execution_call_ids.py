from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from app.endpoints.execution import _ensure_runtime_call_id_available, _runtime_call_id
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


def test_runtime_call_id_trims_valid_client_value():
    assert _runtime_call_id(SimpleNamespace(call_id=" client-call_1 "), "agent") == "client-call_1"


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
