import asyncio

import pytest

from framework.models.approval_models import ApprovalRequest, ApprovalResponse, ApprovalStatus
from framework.services.approval_manager import ApprovalManager

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def _approval_request() -> ApprovalRequest:
    return ApprovalRequest(
        id="approval_1",
        tool_id="tool_1",
        tool_name="send_email",
        arguments={"to": "alex@example.com"},
        conversation_id="conv_1",
        user_id="auth0|alice",
    )


def _approval_response() -> ApprovalResponse:
    return ApprovalResponse(
        request_id="approval_1",
        status=ApprovalStatus.APPROVED,
        approver="auth0|alice",
    )


@pytest.mark.asyncio
async def test_resolve_request_persists_before_releasing_waiter(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request()
    response = _approval_response()
    future = asyncio.get_running_loop().create_future()
    manager.response_futures[request.id] = future

    async def _persist_response_state(persisted_request, persisted_response):
        assert persisted_request is request
        assert persisted_response is response
        assert not future.done()

    monkeypatch.setattr(manager, "_persist_response_state", _persist_response_state)

    await manager._resolve_request(request, response)

    assert future.done()
    assert future.result() is response
    assert request.id not in manager.resolving_requests


@pytest.mark.asyncio
async def test_resolve_request_does_not_release_waiter_when_persist_fails(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request()
    response = _approval_response()
    future = asyncio.get_running_loop().create_future()
    manager.response_futures[request.id] = future

    async def _persist_response_state(_request, _response):
        raise RuntimeError("durable write failed")

    monkeypatch.setattr(manager, "_persist_response_state", _persist_response_state)

    with pytest.raises(RuntimeError, match="durable write failed"):
        await manager._resolve_request(request, response)

    assert not future.done()
    assert request.id not in manager.resolving_requests
