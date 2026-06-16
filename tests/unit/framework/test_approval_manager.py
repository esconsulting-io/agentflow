import asyncio

import pytest

from framework.models.approval_models import ApprovalRequest, ApprovalResponse, ApprovalStats, ApprovalStatus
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
async def test_update_statistics_concurrent_updates_are_consistent():
    manager = ApprovalManager()
    request = _approval_request()

    count = 100
    await asyncio.gather(*(manager._update_statistics(request, _approval_response(), 2.0) for _ in range(count)))

    stats = manager.approval_stats[request.tool_id]
    assert stats.total_requests == count
    assert stats.approved_count == count
    # Running average of a constant 2.0 must stay exactly 2.0 — a torn
    # read-modify-write of total_requests would corrupt the divisor.
    assert stats.avg_response_time == pytest.approx(2.0)
    assert stats.success_rate == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_update_statistics_holds_stats_lock_during_mutation(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request()

    # The mutation of the shared per-tool stats must run while _stats_lock is
    # held so concurrent updates cannot interleave the read-modify-write.
    locked_during_mutation = False
    original_calculate = ApprovalStats.calculate_success_rate

    def _probe(self):
        nonlocal locked_during_mutation
        locked_during_mutation = manager._stats_lock.locked()
        return original_calculate(self)

    monkeypatch.setattr(ApprovalStats, "calculate_success_rate", _probe)

    await manager._update_statistics(request, _approval_response(), 1.0)

    assert locked_during_mutation is True


@pytest.mark.asyncio
async def test_update_statistics_drops_tool_from_auto_approval_cache_on_low_success():
    manager = ApprovalManager()
    request = _approval_request()
    manager.auto_approval_cache.add(request.tool_id)

    denied = ApprovalResponse(
        request_id="approval_1",
        status=ApprovalStatus.DENIED,
        approver="auth0|alice",
    )
    await manager._update_statistics(request, denied, 1.0)

    stats = manager.approval_stats[request.tool_id]
    assert stats.total_requests == 1
    assert stats.denied_count == 1
    assert stats.success_rate == pytest.approx(0.0)
    assert request.tool_id not in manager.auto_approval_cache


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
