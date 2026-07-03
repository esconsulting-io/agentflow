import asyncio
import contextlib
from datetime import datetime, timedelta, timezone

import pytest

from framework.database.connection import tenant_context
from framework.models.approval_models import (
    ApprovalInvalidStatusError,
    ApprovalOrphanedError,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalStats,
    ApprovalStatus,
)
from framework.services import approval_manager as approval_manager_module
from framework.services.approval_manager import ApprovalManager
from tests.utils.approval_artifacts import install_approval_artifact_store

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


class _FakeApprovalRedis:
    def __init__(self):
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key: str):
        return self.values.get(key)

    async def setex(self, key: str, ttl_seconds: int, value: str):
        self.values[key] = value
        self.ttls[key] = ttl_seconds
        return True

    async def ttl(self, key: str):
        return self.ttls.get(key, -1)

    async def exists(self, key: str):
        return key in self.values

    async def delete(self, *keys: str):
        for key in keys:
            self.values.pop(key, None)
            self.ttls.pop(key, None)
        return len(keys)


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
async def test_update_statistics_tracks_orphaned_terminal_state():
    manager = ApprovalManager()
    request = _approval_request()

    orphaned = ApprovalResponse(
        request_id="approval_1",
        status=ApprovalStatus.ORPHANED,
        approver="system",
    )
    await manager._update_statistics(request, orphaned, 1.0)

    stats = manager.approval_stats[request.tool_id]
    assert stats.total_requests == 1
    assert stats.orphaned_count == 1
    assert stats.success_rate == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_durable_statistics_include_response_time_average(monkeypatch):
    manager = ApprovalManager()
    install_approval_artifact_store(monkeypatch)
    first_request = _approval_request()
    second_request = _approval_request().model_copy(update={"id": "approval_2"})

    await manager._ensure_persisted_request(first_request)
    first_response = _approval_response()
    first_response.response_time_seconds = 3.0
    await manager._persist_response_state(first_request, first_response)

    await manager._ensure_persisted_request(second_request)
    second_response = _approval_response().model_copy(update={"request_id": "approval_2", "response_time_seconds": 1.0})
    await manager._persist_response_state(second_request, second_response)

    stats = await manager.get_approval_statistics(first_request.tool_id)

    assert stats is not None
    assert stats.total_requests == 2
    assert stats.approved_count == 2
    assert stats.avg_response_time == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_register_pending_request_persists_before_returning_waiter(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)

    await manager.register_pending_request(request)

    assert request.id in store
    assert store[request.id].state["status"] == ApprovalStatus.PENDING.value
    assert await fake_redis.exists(manager._redis_request_key(request.id, None))
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_get_pending_approvals_merges_durable_requests_even_with_local_non_durable_pending(monkeypatch):
    install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    durable_request = _approval_request()
    local_request = _approval_request().model_copy(
        update={
            "id": "local_approval",
            "conversation_id": None,
        }
    )
    manager.pending_requests[local_request.id] = local_request

    await manager._ensure_persisted_request(durable_request)

    pending = await manager.get_pending_approvals(approver_id="auth0|alice")

    assert {request.id for request in pending} == {durable_request.id, local_request.id}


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


@pytest.mark.asyncio
async def test_human_response_status_must_be_decision():
    manager = ApprovalManager()

    with pytest.raises(ApprovalInvalidStatusError):
        await manager.respond_to_approval(
            request_id="missing",
            status=ApprovalStatus.PENDING,
            approver_id="auth0|alice",
        )


@pytest.mark.asyncio
async def test_human_response_status_rejects_unknown_raw_string():
    manager = ApprovalManager()

    with pytest.raises(ApprovalInvalidStatusError, match="'archive'"):
        await manager.respond_to_approval(
            request_id="missing",
            status="archive",
            approver_id="auth0|alice",
        )


@pytest.mark.asyncio
async def test_response_without_live_waiter_marks_durable_request_orphaned(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()

    async def _no_redis():
        return None

    monkeypatch.setattr("framework.services.approval_manager.get_shared_redis", _no_redis)

    await manager._ensure_persisted_request(request)

    with pytest.raises(ApprovalOrphanedError):
        await manager.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.APPROVED,
            approver_id="auth0|alice",
            reason="looks good",
        )

    artifact = store[request.id]
    assert artifact.state["status"] == ApprovalStatus.ORPHANED.value
    assert artifact.state["approver"] == "system"
    assert "approved_at" not in artifact.state
    assert "orphaned_at" in artifact.state


@pytest.mark.asyncio
async def test_redis_response_without_durable_ack_is_not_reported_as_success(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_manager_module, "_REMOTE_RESPONSE_ACK_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(approval_manager_module, "_REMOTE_RESPONSE_ACK_POLL_SECONDS", 0.001)

    await manager._ensure_persisted_request(request)
    await manager._store_request_in_redis(request, ttl_seconds=60)

    with pytest.raises(ApprovalOrphanedError):
        await manager.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.APPROVED,
            approver_id="auth0|alice",
            reason="looks good",
        )

    artifact = store[request.id]
    assert artifact.state["status"] == ApprovalStatus.ORPHANED.value
    assert artifact.state["approver"] == "system"
    assert "approved_at" not in artifact.state


@pytest.mark.asyncio
async def test_remote_cancel_uses_redis_and_wakes_owner(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    owner = ApprovalManager()
    responder = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_manager_module, "_REDIS_POLL_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(approval_manager_module, "_REMOTE_RESPONSE_ACK_POLL_SECONDS", 0.001)

    future = await owner.register_pending_request(request)
    poll_task = owner.redis_tasks[request.id]
    try:
        for _ in range(20):
            if await fake_redis.exists(owner._redis_request_key(request.id, None)):
                break
            await asyncio.sleep(0.001)
        else:
            raise AssertionError("approval request was not mirrored to Redis")

        cancelled = await responder.cancel_approval(
            request.id,
            reason="user cancelled",
            canceller_id="auth0|alice",
        )

        assert cancelled is True
        response = await asyncio.wait_for(future, timeout=1)
        assert response.status == ApprovalStatus.CANCELLED
        assert response.reason == "user cancelled"
        assert store[request.id].state["status"] == ApprovalStatus.CANCELLED.value
        assert "cancelled_at" in store[request.id].state
    finally:
        if not poll_task.done():
            poll_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await poll_task
        await owner._cleanup_request(request.id)


@pytest.mark.asyncio
async def test_cancel_without_live_waiter_marks_durable_request_orphaned(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()

    async def _no_redis():
        return None

    monkeypatch.setattr("framework.services.approval_manager.get_shared_redis", _no_redis)

    await manager._ensure_persisted_request(request)

    with pytest.raises(ApprovalOrphanedError):
        await manager.cancel_approval(
            request.id,
            reason="user cancelled",
            canceller_id="auth0|alice",
        )

    artifact = store[request.id]
    assert artifact.state["status"] == ApprovalStatus.ORPHANED.value
    assert artifact.state["approver"] == "system"
    assert "cancelled_at" not in artifact.state


@pytest.mark.asyncio
async def test_request_approval_task_cancellation_updates_fallback_stats(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request().model_copy(update={"conversation_id": None})

    async def _no_redis():
        return None

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _no_redis)

    task = asyncio.create_task(manager.request_approval(request))
    for _ in range(20):
        if request.id in manager.pending_requests:
            break
        await asyncio.sleep(0.001)
    else:
        raise AssertionError("approval request was not registered as pending")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    stats = manager.approval_stats[request.tool_id]
    assert stats.total_requests == 1
    assert stats.cancelled_count == 1
    assert request.id not in manager.pending_requests


@pytest.mark.asyncio
async def test_cleanup_expired_requests_ignores_in_memory_requests_from_other_tenants(monkeypatch):
    manager = ApprovalManager()
    now = datetime.now(timezone.utc)
    request = _approval_request().model_copy(
        update={
            "id": "approval_tenant_b",
            "timestamp": now - timedelta(minutes=10),
            "expires_at": now - timedelta(minutes=1),
        }
    )
    future = asyncio.get_running_loop().create_future()
    manager.pending_requests[request.id] = request
    manager.response_futures[request.id] = future
    manager.request_tenants[request.id] = "tenant_b"

    async def _list_approval_requests(conversation_id=None):  # noqa: ARG001
        return []

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.list_approval_requests",
        _list_approval_requests,
    )

    async with tenant_context("tenant_a"):
        cleaned_up = await manager.cleanup_expired_requests()

    assert cleaned_up == 0
    assert not future.done()


@pytest.mark.asyncio
async def test_cleanup_orphaned_requests_marks_stale_pending_when_redis_not_configured(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()

    async def _no_redis():
        return None

    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _no_redis)

    await manager._ensure_persisted_request(request)

    orphaned = await manager.cleanup_orphaned_requests()

    assert orphaned == 1
    assert store[request.id].state["status"] == ApprovalStatus.ORPHANED.value


@pytest.mark.asyncio
async def test_cleanup_orphaned_requests_skips_when_configured_redis_is_unavailable(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()

    async def _no_redis():
        return None

    monkeypatch.setenv("REDIS_URL", "redis://redis.example.test:6379/0")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _no_redis)

    await manager._ensure_persisted_request(request)

    orphaned = await manager.cleanup_orphaned_requests()

    assert orphaned == 0
    assert store[request.id].state["status"] == ApprovalStatus.PENDING.value
