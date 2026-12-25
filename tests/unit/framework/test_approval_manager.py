import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.approvals import approval_redis_coordination as approval_redis_module
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.database.connection import require_resolved_tenant_name, set_current_tenant, tenant_context
from agentflow_core.models.approval_models import (
    ApprovalDecisionOutcome,
    ApprovalInvalidStatusError,
    ApprovalNotFoundError,
    ApprovalOrphanedError,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalStatus,
    PendingApprovalPage,
)
from agentflow_core.tools import approval_manager as approval_manager_module
from agentflow_core.tools.approval_manager import ApprovalManager
from tests.fixtures.process_settings import configure_process_settings, reset_process_settings
from tests.fixtures.redis_scripts import RegisteredScriptRedis
from tests.utils.approval_artifacts import install_approval_artifact_store


@pytest.fixture(autouse=True)
async def _bound_approval_tenant():
    async with tenant_context("approval-unit-tenant"):
        yield


def _approval_request(*, timeout_seconds: int | None = None) -> ApprovalRequest:
    return ApprovalRequest(
        id="approval_1",
        tool_id="tool_1",
        tool_name="send_email",
        arguments={"to": "alex@example.com"},
        conversation_id="conv_1",
        user_id="auth0|alice",
        timeout_seconds=timeout_seconds,
    )


def _approval_response() -> ApprovalResponse:
    return ApprovalResponse(
        request_id="approval_1",
        status=ApprovalStatus.APPROVED,
        approver="auth0|alice",
    )


def _disable_distributed_coordination(monkeypatch) -> None:
    reset_process_settings(monkeypatch, "UVICORN_WORKERS", "WEB_CONCURRENCY", "GUNICORN_WORKERS")
    monkeypatch.setattr(approval_manager_module.config_settings, "REDIS_URL", None)


def test_approval_defaults_never_expire() -> None:
    config = ApprovalConfig()
    request = _approval_request()

    assert config.timeout_seconds is None
    assert request.timeout_seconds is None
    assert request.expires_at is None
    assert request.is_expired() is False
    assert request.time_remaining() is None


@pytest.mark.parametrize("timeout_seconds", [True, "30", 1, 29, 86401])
def test_approval_config_rejects_invalid_timeout_contract(timeout_seconds: object) -> None:
    with pytest.raises(ValueError):
        ApprovalConfig(timeout_seconds=timeout_seconds)


def test_approval_escalation_requires_an_explicit_timeout() -> None:
    with pytest.raises(ValueError, match="escalate_on_timeout requires timeout_seconds"):
        ApprovalConfig(escalate_on_timeout=True)

    config = ApprovalConfig(timeout_seconds=120, escalate_on_timeout=True)
    assert config.timeout_seconds == 120
    assert config.escalate_on_timeout is True


@pytest.mark.asyncio
async def test_registration_rejects_escalation_without_request_timeout() -> None:
    manager = ApprovalManager()

    with pytest.raises(ValueError, match="requires request.timeout_seconds"):
        await manager.register_pending_request(
            _approval_request(),
            escalate_on_timeout=True,
        )


class _FakeApprovalRedis(RegisteredScriptRedis):
    def __init__(self):
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.mget_calls = 0
        self.setex_calls = 0
        self.expire_calls = 0
        self.pipeline_execute_calls = 0
        self.expire_event: asyncio.Event | None = None
        self.set_event: asyncio.Event | None = None
        self.heartbeat_error: Exception | None = None
        self.missing_get_event: asyncio.Event | None = None
        self.continue_missing_get: asyncio.Event | None = None

    async def get(self, key: str):
        value = self.values.get(key)
        if value is None and self.missing_get_event is not None and self.continue_missing_get is not None:
            self.missing_get_event.set()
            await self.continue_missing_get.wait()
        return value

    async def mget(self, keys: list[str]):
        self.mget_calls += 1
        return [self.values.get(key) for key in keys]

    async def eval(self, script, numkeys, request_key, response_key, orphan_claim, payload, fallback_ttl):
        assert script == approval_redis_module._RESPOND_TO_OWNED_REQUEST_SCRIPT
        assert numkeys == 2
        current = await self.get(request_key)
        if current is None or current == orphan_claim:
            return approval_redis_module.RemoteApprovalOutcome.NO_OWNER
        if response_key in self.values:
            return approval_redis_module.RemoteApprovalOutcome.ALREADY_DECIDED
        ttl = self.ttls.get(request_key, -1)
        self.values[response_key] = payload
        self.ttls[response_key] = ttl if ttl > 0 else fallback_ttl
        return approval_redis_module.RemoteApprovalOutcome.ACCEPTED

    def pipeline(self, *, transaction: bool):
        assert transaction is False
        redis = self

        class _Pipeline(RegisteredScriptRedis):
            def __init__(self):
                self.operations: list[tuple[str, str, int | None, str | None]] = []

            def expire(self, key: str, ttl_seconds: int):
                self.operations.append(("expire", key, ttl_seconds, None))

            def exists(self, key: str):
                self.operations.append(("exists", key, None, None))

            def set(self, key: str, value: str, *, ex: int, nx: bool):
                assert nx is True
                self.operations.append(("set", key, ex, value))

            def eval(self, script: str, numkeys: int, key: str, expected: str, ttl_seconds: int):
                assert script == approval_redis_module._HEARTBEAT_OWNED_LEASE_SCRIPT
                assert numkeys == 1
                self.operations.append(("eval", key, ttl_seconds, expected))

            async def execute(self):
                redis.pipeline_execute_calls += 1
                results = []
                for operation, key, ttl_seconds, value in self.operations:
                    if operation == "expire":
                        assert ttl_seconds is not None
                        results.append(await redis.expire(key, ttl_seconds))
                    elif operation == "exists":
                        results.append(await redis.exists(key))
                    elif operation == "set":
                        assert ttl_seconds is not None
                        assert value is not None
                        results.append(await redis.set(key, value, ex=ttl_seconds, nx=True))
                    else:
                        assert ttl_seconds is not None
                        if redis.heartbeat_error is not None:
                            if redis.set_event is not None:
                                redis.set_event.set()
                            raise redis.heartbeat_error
                        current = redis.values.get(key)
                        if current == value:
                            await redis.expire(key, ttl_seconds)
                            results.append(approval_redis_module._LeaseHeartbeatStatus.REFRESHED)
                        elif current is None:
                            redis.values[key] = value
                            redis.ttls[key] = ttl_seconds
                            if redis.set_event is not None:
                                redis.set_event.set()
                            results.append(approval_redis_module._LeaseHeartbeatStatus.RESTORED)
                        else:
                            results.append(approval_redis_module._LeaseHeartbeatStatus.BLOCKED)
                return results

        return _Pipeline()

    async def setex(self, key: str, ttl_seconds: int, value: str):
        self.setex_calls += 1
        self.values[key] = value
        self.ttls[key] = ttl_seconds
        return True

    async def set(self, key: str, value: str, *, ex: int, nx: bool):
        assert nx is True
        if self.set_event is not None:
            self.set_event.set()
        if key in self.values:
            return None
        self.values[key] = value
        self.ttls[key] = ex
        return True

    async def expire(self, key: str, ttl_seconds: int):
        if key not in self.values:
            return False
        self.expire_calls += 1
        self.ttls[key] = ttl_seconds
        if self.expire_event is not None:
            self.expire_event.set()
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
    assert await fake_redis.exists(manager.redis_coordination.request_key(request.id, "approval-unit-tenant"))
    assert request.id not in manager.timeout_tasks
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_approval_response_preserves_escalated_request_state(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request(timeout_seconds=30)
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)

    future = await manager.register_pending_request(request)
    request.escalated = True

    assert (
        await manager.respond_to_approval(
            request.id,
            ApprovalStatus.APPROVED,
            "auth0|alice",
        )
        == ApprovalDecisionOutcome.APPLIED
    )
    response = await future

    assert response.escalated is True
    assert store[request.id].state["escalated"] is True
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_no_timeout_request_refreshes_redis_liveness_lease(monkeypatch):
    install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()
    fake_redis.expire_event = asyncio.Event()

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_redis_module, "REDIS_REQUEST_HEARTBEAT_SECONDS", 0)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)

    future = await manager.register_pending_request(request)
    try:
        await fake_redis.expire_event.wait()

        assert future.done() is False
        assert request.id not in manager.timeout_tasks
        assert fake_redis.expire_calls >= 1
    finally:
        await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_no_timeout_requests_share_one_redis_response_coordinator(monkeypatch):
    install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    first_request = _approval_request()
    second_request = _approval_request().model_copy(update={"id": "approval_2"})
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)

    await manager.register_pending_request(first_request)
    coordinator = manager.redis_coordination.task
    await manager.register_pending_request(second_request)

    assert coordinator is not None
    assert manager.redis_coordination.task is coordinator
    for _ in range(20):
        if fake_redis.mget_calls:
            break
        await asyncio.sleep(0.001)
    assert fake_redis.mget_calls > 0

    await manager.cleanup_request(first_request.id)
    await manager.cleanup_request(second_request.id)


@pytest.mark.asyncio
async def test_redis_coordinator_restarts_when_waiter_arrives_as_task_exits(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request()
    first_poll_entered = asyncio.Event()
    release_first_poll = asyncio.Event()
    restarted_poll_entered = asyncio.Event()
    poll_count = 0

    async def _poll():
        nonlocal poll_count
        poll_count += 1
        if poll_count == 1:
            first_poll_entered.set()
            await release_first_poll.wait()
            return
        restarted_poll_entered.set()
        await asyncio.Event().wait()

    async def _no_redis():
        return None

    _disable_distributed_coordination(monkeypatch)
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _no_redis)
    monkeypatch.setattr(manager.redis_coordination, "_poll", _poll)

    manager.redis_coordination.start()
    first_task = manager.redis_coordination.task
    assert first_task is not None
    await first_poll_entered.wait()

    future = asyncio.get_running_loop().create_future()
    manager.pending_requests[request.id] = request
    manager.request_tenants[request.id] = require_resolved_tenant_name()
    manager.response_futures[request.id] = future
    manager.redis_coordination.start()
    assert manager.redis_coordination.task is first_task

    release_first_poll.set()
    await asyncio.wait_for(restarted_poll_entered.wait(), timeout=1)

    assert manager.redis_coordination.task is not None
    assert manager.redis_coordination.task is not first_task
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_redis_coordinator_restarts_when_waiter_arrives_during_idle_stop(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request()
    first_poll_entered = asyncio.Event()
    cancellation_received = asyncio.Event()
    release_cancellation = asyncio.Event()
    restarted_poll_entered = asyncio.Event()
    poll_count = 0

    async def _poll():
        nonlocal poll_count
        poll_count += 1
        if poll_count == 1:
            first_poll_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                assert current_task is not None
                current_task.uncancel()
                cancellation_received.set()
                await release_cancellation.wait()
                raise
        restarted_poll_entered.set()
        await asyncio.Event().wait()

    async def _no_redis():
        return None

    _disable_distributed_coordination(monkeypatch)
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _no_redis)
    monkeypatch.setattr(manager.redis_coordination, "_poll", _poll)

    manager.redis_coordination.start()
    first_task = manager.redis_coordination.task
    assert first_task is not None
    await first_poll_entered.wait()
    stop_task = asyncio.create_task(manager.redis_coordination.stop_if_idle())
    await cancellation_received.wait()

    future = asyncio.get_running_loop().create_future()
    manager.pending_requests[request.id] = request
    manager.request_tenants[request.id] = require_resolved_tenant_name()
    manager.response_futures[request.id] = future
    manager.redis_coordination.start()
    assert manager.redis_coordination.task is first_task

    release_cancellation.set()
    await stop_task
    await asyncio.wait_for(restarted_poll_entered.wait(), timeout=1)

    assert manager.redis_coordination.task is not None
    assert manager.redis_coordination.task is not first_task
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_redis_coordinator_does_not_restart_after_poll_failure(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request()
    future = asyncio.get_running_loop().create_future()
    manager.pending_requests[request.id] = request
    manager.request_tenants[request.id] = require_resolved_tenant_name()
    manager.response_futures[request.id] = future

    async def _fail():
        raise RuntimeError("poll failed")

    monkeypatch.setattr(manager.redis_coordination, "_poll", _fail)

    manager.redis_coordination.start()
    task = manager.redis_coordination.task
    assert task is not None
    with pytest.raises(RuntimeError, match="poll failed"):
        await task

    assert manager.redis_coordination.task is None
    future.cancel()


@pytest.mark.asyncio
async def test_redis_coordinator_backs_off_during_outage(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request()
    future = asyncio.get_running_loop().create_future()
    manager.pending_requests[request.id] = request
    manager.request_tenants[request.id] = require_resolved_tenant_name()
    manager.response_futures[request.id] = future
    sleep_delays: list[float] = []

    async def _unavailable(_requests):
        return {}, "redis unavailable"

    async def _sleep(delay: float):
        sleep_delays.append(delay)
        if len(sleep_delays) == 3:
            future.set_result(_approval_response())

    monkeypatch.setattr(manager.redis_coordination, "read_responses", _unavailable)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.5)
    monkeypatch.setattr(approval_redis_module, "asyncio", SimpleNamespace(**(vars(asyncio) | {"sleep": _sleep})))

    await manager.redis_coordination.run()

    assert sleep_delays == [0.5, 1.0, 2.0]


@pytest.mark.asyncio
async def test_redis_coordinator_backs_off_failed_durable_response_writes(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request().model_copy(update={"conversation_id": None})
    future = asyncio.get_running_loop().create_future()
    manager.pending_requests[request.id] = request
    manager.request_tenants[request.id] = require_resolved_tenant_name()
    manager.response_futures[request.id] = future
    clock = 0.0
    resolution_attempts = 0

    async def _responses(_requests):
        return {request.id: _approval_response().model_dump_json()}, None

    async def _fail_resolution(_request, _response):
        nonlocal resolution_attempts
        resolution_attempts += 1
        raise RuntimeError("database unavailable")

    async def _sleep(delay: float):
        nonlocal clock
        clock += delay
        if clock >= 4:
            future.set_result(_approval_response())

    monkeypatch.setattr(manager.redis_coordination, "read_responses", _responses)
    monkeypatch.setattr(manager, "_resolve_request", _fail_resolution)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.5)
    monkeypatch.setattr(approval_redis_module, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(approval_redis_module, "asyncio", SimpleNamespace(**(vars(asyncio) | {"sleep": _sleep})))

    await manager.redis_coordination.run()

    assert resolution_attempts == 3


@pytest.mark.asyncio
async def test_local_approval_without_redis_does_not_start_coordinator(monkeypatch):
    install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()

    async def _no_redis():
        return None

    _disable_distributed_coordination(monkeypatch)
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _no_redis)

    future = await manager.register_pending_request(request)

    assert future.done() is False
    assert manager.redis_coordination.task is None
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_redis_outage_converges_owner_waiter_from_durable_orphan(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    owner = ApprovalManager()
    sibling = ApprovalManager()
    request = _approval_request()

    class _OutageRedis(_FakeApprovalRedis):
        unavailable = False

        async def get(self, key: str):
            if self.unavailable:
                raise ConnectionError("redis unavailable")
            return await super().get(key)

        async def expire(self, key: str, ttl_seconds: int):
            if self.unavailable:
                raise ConnectionError("redis unavailable")
            return await super().expire(key, ttl_seconds)

    fake_redis = _OutageRedis()

    async def _redis():
        return fake_redis

    original_get_approval_response = ArtifactService.get_approval_response
    durable_read_attempts = 0

    async def _flaky_get_approval_response(request_id: str):
        nonlocal durable_read_attempts
        durable_read_attempts += 1
        if durable_read_attempts == 1:
            raise RuntimeError("durable read unavailable")
        return await original_get_approval_response(request_id)

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_redis_module, "REDIS_REQUEST_HEARTBEAT_SECONDS", 0)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(ArtifactService, "get_approval_response", _flaky_get_approval_response)

    future = await owner.register_pending_request(request)
    fake_redis.unavailable = True
    assert await sibling._mark_request_orphaned(request) is True

    response = await asyncio.wait_for(future, timeout=1)

    assert response.status == ApprovalStatus.ORPHANED
    assert store[request.id].state["status"] == ApprovalStatus.ORPHANED.value
    assert durable_read_attempts >= 2
    await owner.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_redis_response_retries_after_transient_persistence_failure(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    original_persist_response_state = manager._persist_response_state
    persistence_attempts = 0

    async def _flaky_persist_response_state(persisted_request, response):
        nonlocal persistence_attempts
        persistence_attempts += 1
        if persistence_attempts == 1:
            raise RuntimeError("database unavailable")
        return await original_persist_response_state(persisted_request, response)

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(manager, "_persist_response_state", _flaky_persist_response_state)

    future = await manager.register_pending_request(request)
    fake_redis.values[manager.redis_coordination.response_key(request.id, "approval-unit-tenant")] = (
        _approval_response().model_dump_json()
    )

    response = await asyncio.wait_for(future, timeout=1)

    assert response.status == ApprovalStatus.APPROVED
    assert persistence_attempts >= 2
    assert store[request.id].state["status"] == ApprovalStatus.APPROVED.value
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_malformed_redis_response_fails_closed_without_stranding_waiter(monkeypatch):
    install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)

    future = await manager.register_pending_request(request)
    fake_redis.values[manager.redis_coordination.response_key(request.id, "approval-unit-tenant")] = '{"request_id":'

    response = await asyncio.wait_for(future, timeout=1)

    assert response.status == ApprovalStatus.ORPHANED
    assert response.reason == "Malformed mirrored approval response."
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_explicit_timeout_poll_recovers_after_redis_is_available(monkeypatch):
    install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request(timeout_seconds=30)
    future = asyncio.get_running_loop().create_future()
    manager.pending_requests[request.id] = request
    manager.request_tenants[request.id] = require_resolved_tenant_name()
    manager.response_futures[request.id] = future
    poll_count = 0

    async def _responses(_requests):
        nonlocal poll_count
        poll_count += 1
        if poll_count < 3:
            return {}, "redis unavailable"
        return {request.id: _approval_response().model_dump_json()}, None

    async def _sleep(_delay):
        return None

    monkeypatch.setattr(manager.redis_coordination, "read_responses", _responses)
    monkeypatch.setattr(approval_redis_module.asyncio, "sleep", _sleep)

    await manager.redis_coordination.run()

    assert poll_count == 3
    assert future.result().status == ApprovalStatus.APPROVED


@pytest.mark.asyncio
async def test_multi_worker_registration_fails_closed_when_owner_lease_cannot_be_stored(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()

    class _FailingRedis(_FakeApprovalRedis):
        async def setex(self, key: str, ttl_seconds: int, value: str):
            raise ConnectionError("redis unavailable")

    async def _redis():
        return _FailingRedis()

    configure_process_settings(monkeypatch, WEB_CONCURRENCY="2")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)

    with pytest.raises(ApprovalOrphanedError):
        await manager.register_pending_request(request)

    assert store[request.id].state["status"] == ApprovalStatus.ORPHANED.value
    assert request.id not in manager.pending_requests
    assert request.id not in manager.response_futures


@pytest.mark.asyncio
async def test_multi_worker_owner_restores_missing_liveness_lease(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()
    fake_redis.set_event = asyncio.Event()

    async def _redis():
        return fake_redis

    configure_process_settings(monkeypatch, WEB_CONCURRENCY="2")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_redis_module, "REDIS_REQUEST_HEARTBEAT_SECONDS", 0)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)

    future = await manager.register_pending_request(request)
    await fake_redis.delete(manager.redis_coordination.request_key(request.id, "approval-unit-tenant"))
    await asyncio.wait_for(fake_redis.set_event.wait(), timeout=1)

    assert await fake_redis.exists(manager.redis_coordination.request_key(request.id, "approval-unit-tenant"))
    assert future.done() is False
    assert store[request.id].state["status"] == ApprovalStatus.PENDING.value
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_single_worker_replica_restores_missing_liveness_lease(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()
    fake_redis.set_event = asyncio.Event()

    async def _redis():
        return fake_redis

    reset_process_settings(monkeypatch, "UVICORN_WORKERS", "WEB_CONCURRENCY", "GUNICORN_WORKERS")
    monkeypatch.setattr(approval_manager_module.config_settings, "REDIS_URL", "redis://approval-coordination")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_redis_module, "REDIS_REQUEST_HEARTBEAT_SECONDS", 0)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)

    future = await manager.register_pending_request(request)
    await fake_redis.delete(manager.redis_coordination.request_key(request.id, "approval-unit-tenant"))
    await asyncio.wait_for(fake_redis.set_event.wait(), timeout=1)

    assert await fake_redis.exists(manager.redis_coordination.request_key(request.id, "approval-unit-tenant"))
    assert future.done() is False
    assert store[request.id].state["status"] == ApprovalStatus.PENDING.value
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_redis_refresh_error_is_not_treated_as_confirmed_lease_loss(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request()

    class _RefreshFailingRedis(_FakeApprovalRedis):
        async def expire(self, key: str, ttl_seconds: int):
            raise ConnectionError("redis unavailable")

    fake_redis = _RefreshFailingRedis()
    await fake_redis.setex(
        manager.redis_coordination.request_key(request.id, "approval-unit-tenant"), 300, request.model_dump_json()
    )

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)

    refreshed = await manager.redis_coordination.heartbeat_liveness_batch([request])

    assert refreshed == {request.id: None}
    assert await fake_redis.exists(manager.redis_coordination.request_key(request.id, "approval-unit-tenant"))


@pytest.mark.asyncio
async def test_liveness_restore_does_not_overwrite_a_concurrent_lease(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request()
    concurrent_request = request.model_copy(update={"arguments": {"to": "winner@example.com"}})
    fake_redis = _FakeApprovalRedis()
    request_key = manager.redis_coordination.request_key(request.id, "approval-unit-tenant")
    await fake_redis.setex(request_key, 300, concurrent_request.model_dump_json())

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)

    restored = await manager.redis_coordination.heartbeat_liveness_batch([request])

    assert restored == {request.id: approval_redis_module._LeaseHeartbeatStatus.BLOCKED}
    assert await fake_redis.get(request_key) == concurrent_request.model_dump_json()


@pytest.mark.asyncio
async def test_restored_owner_lease_fences_orphan_claim(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)

    restored = await manager.redis_coordination.heartbeat_liveness_batch([request])
    claimed = await manager.redis_coordination.claim_missing_for_orphan_batch([request])

    assert restored == {request.id: approval_redis_module._LeaseHeartbeatStatus.RESTORED}
    assert claimed == {request.id: False}


@pytest.mark.asyncio
async def test_orphan_claim_fences_owner_restore_and_remote_decision(monkeypatch):
    install_approval_artifact_store(monkeypatch)
    owner = ApprovalManager()
    cleanup = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()
    future = asyncio.get_running_loop().create_future()

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    await owner._ensure_persisted_request(request)
    owner.pending_requests[request.id] = request
    owner.request_tenants[request.id] = require_resolved_tenant_name()
    owner.response_futures[request.id] = future

    claimed = await cleanup.redis_coordination.claim_missing_for_orphan_batch([request])
    refreshed = await owner.redis_coordination.heartbeat_liveness_batch([request])
    accepted = await cleanup.redis_coordination.respond(
        request=request,
        status=ApprovalStatus.APPROVED,
        approver_id="auth0|alice",
        reason=None,
        modified_arguments=None,
    )
    orphaned = await cleanup._mark_request_orphaned(request)
    settled = await owner._settle_waiter_from_durable_terminal(request.id)

    assert claimed == {request.id: True}
    assert refreshed == {request.id: approval_redis_module._LeaseHeartbeatStatus.BLOCKED}
    assert accepted == approval_redis_module.RemoteApprovalOutcome.NO_OWNER
    assert orphaned is True
    assert settled is True
    assert (await future).status == ApprovalStatus.ORPHANED
    await owner.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_restored_lease_retries_failed_durable_reconciliation(monkeypatch):
    install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()
    reconciled = asyncio.Event()
    reconciliation_calls = 0

    async def _redis():
        return fake_redis

    async def _reconcile(_request_id: str) -> bool | None:
        nonlocal reconciliation_calls
        reconciliation_calls += 1
        if reconciliation_calls == 1:
            return None
        reconciled.set()
        return False

    configure_process_settings(monkeypatch, WEB_CONCURRENCY="2")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(manager, "_settle_waiter_from_durable_terminal", _reconcile)
    monkeypatch.setattr(approval_redis_module, "REDIS_REQUEST_HEARTBEAT_SECONDS", 0)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)

    future = await manager.register_pending_request(request)
    await fake_redis.delete(manager.redis_coordination.request_key(request.id, "approval-unit-tenant"))
    await asyncio.wait_for(reconciled.wait(), timeout=1)

    assert reconciliation_calls == 2
    assert future.done() is False
    assert request.id not in manager.redis_coordination.unconfirmed_lease_restore_ids
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_live_waiter_stays_pending_when_missing_lease_cannot_be_restored(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()
    fake_redis.set_event = asyncio.Event()
    fake_redis.heartbeat_error = ConnectionError("redis unavailable")

    async def _redis():
        return fake_redis

    configure_process_settings(monkeypatch, WEB_CONCURRENCY="2")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_redis_module, "REDIS_REQUEST_HEARTBEAT_SECONDS", 0)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)

    future = await manager.register_pending_request(request)
    await fake_redis.delete(manager.redis_coordination.request_key(request.id, "approval-unit-tenant"))
    await asyncio.wait_for(fake_redis.set_event.wait(), timeout=1)

    assert future.done() is False
    assert store[request.id].state["status"] == ApprovalStatus.PENDING.value
    await manager.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_request_timeout_arms_timeout_task(monkeypatch):
    install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request(timeout_seconds=30)

    async def _no_redis():
        return None

    _disable_distributed_coordination(monkeypatch)
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _no_redis)

    future = await manager.register_pending_request(request)
    try:
        assert request.timeout_seconds == 30
        assert request.expires_at is not None
        assert request.time_remaining() is not None
        assert request.id in manager.timeout_tasks
        assert future.done() is False
    finally:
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
    manager.request_tenants[local_request.id] = require_resolved_tenant_name()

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
        return True

    monkeypatch.setattr(manager, "_persist_response_state", _persist_response_state)

    await manager._resolve_request(request, response)

    assert future.done()
    assert future.result() is response
    assert request.id not in manager.resolving_requests


@pytest.mark.asyncio
async def test_concurrent_terminal_responses_persist_and_release_only_the_first_winner(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request()
    approved = _approval_response()
    denied = _approval_response().model_copy(update={"status": ApprovalStatus.DENIED})
    future = asyncio.get_running_loop().create_future()
    manager.response_futures[request.id] = future
    persistence_started = asyncio.Event()
    allow_persistence = asyncio.Event()
    persisted_responses: list[ApprovalResponse] = []

    async def _persist_response_state(_request, response):
        persisted_responses.append(response)
        persistence_started.set()
        await allow_persistence.wait()
        return True

    monkeypatch.setattr(manager, "_persist_response_state", _persist_response_state)

    winning_resolution = asyncio.create_task(manager._resolve_request(request, approved))
    await persistence_started.wait()
    competing_resolution = await manager._resolve_request(request, denied)
    allow_persistence.set()
    winner = await winning_resolution

    assert competing_resolution is None
    assert winner is approved
    assert persisted_responses == [approved]
    assert future.result() is approved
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

    _disable_distributed_coordination(monkeypatch)
    monkeypatch.setattr("agentflow_core.tools.approval_manager.get_shared_redis", _no_redis)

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
async def test_response_loads_legacy_persisted_timeout_before_orphaning(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request(timeout_seconds=300)

    async def _no_redis():
        return None

    _disable_distributed_coordination(monkeypatch)
    monkeypatch.setattr("agentflow_core.tools.approval_manager.get_shared_redis", _no_redis)

    await manager._ensure_persisted_request(request)
    store[request.id].content["timestamp"] = (request.timestamp - timedelta(minutes=10)).isoformat()

    with pytest.raises(ApprovalOrphanedError):
        await manager.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.APPROVED,
            approver_id="auth0|alice",
            reason="looks good",
        )

    assert store[request.id].state["status"] == ApprovalStatus.ORPHANED.value
    assert "orphaned_at" in store[request.id].state


@pytest.mark.asyncio
async def test_multi_worker_response_marks_stale_request_orphaned_when_owner_lease_is_absent(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request().model_copy(update={"timestamp": datetime.now(timezone.utc) - timedelta(minutes=10)})
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    configure_process_settings(monkeypatch, WEB_CONCURRENCY="2")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)

    await manager._ensure_persisted_request(request)

    with pytest.raises(ApprovalOrphanedError):
        await manager.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.APPROVED,
            approver_id="auth0|alice",
        )

    assert store[request.id].state["status"] == ApprovalStatus.ORPHANED.value


@pytest.mark.asyncio
async def test_remote_missing_lease_cannot_orphan_after_owner_restores_it(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    owner = ApprovalManager()
    responder = ApprovalManager()
    request = _approval_request().model_copy(update={"timestamp": datetime.now(timezone.utc) - timedelta(minutes=10)})
    fake_redis = _FakeApprovalRedis()
    fake_redis.missing_get_event = asyncio.Event()
    fake_redis.continue_missing_get = asyncio.Event()

    async def _redis():
        return fake_redis

    configure_process_settings(monkeypatch, WEB_CONCURRENCY="2")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    await owner._ensure_persisted_request(request)

    response_task = asyncio.create_task(
        responder.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.APPROVED,
            approver_id="auth0|alice",
        )
    )
    await fake_redis.missing_get_event.wait()
    heartbeat = await owner.redis_coordination.heartbeat_liveness_batch([request])
    fake_redis.continue_missing_get.set()
    outcome = await response_task

    assert heartbeat == {request.id: approval_redis_module._LeaseHeartbeatStatus.RESTORED}
    assert outcome == ApprovalDecisionOutcome.REJECTED
    assert store[request.id].state["status"] == ApprovalStatus.PENDING.value


@pytest.mark.asyncio
async def test_multi_worker_response_does_not_orphan_fresh_request_during_lease_grace(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    configure_process_settings(monkeypatch, WEB_CONCURRENCY="2")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)

    await manager._ensure_persisted_request(request)

    applied = await manager.respond_to_approval(
        request_id=request.id,
        status=ApprovalStatus.APPROVED,
        approver_id="auth0|alice",
    )

    assert applied == ApprovalDecisionOutcome.REJECTED
    assert store[request.id].state["status"] == ApprovalStatus.PENDING.value


@pytest.mark.asyncio
async def test_redis_response_is_reported_as_accepted_before_durable_resolution(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    await manager._ensure_persisted_request(request)
    await manager.redis_coordination.store_request(request, ttl_seconds=60)

    outcome = await manager.respond_to_approval(
        request_id=request.id,
        status=ApprovalStatus.APPROVED,
        approver_id="auth0|alice",
        reason="looks good",
    )

    artifact = store[request.id]
    assert outcome == ApprovalDecisionOutcome.ACCEPTED
    assert artifact.state["status"] == ApprovalStatus.PENDING.value
    assert "approved_at" not in artifact.state


@pytest.mark.asyncio
async def test_competing_remote_decisions_atomically_claim_one_durable_winner(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    owner = ApprovalManager()
    first_responder = ApprovalManager()
    second_responder = ApprovalManager()
    request = _approval_request()
    future = asyncio.get_running_loop().create_future()
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    configure_process_settings(monkeypatch, WEB_CONCURRENCY="2")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    await owner._ensure_persisted_request(request)
    await owner.redis_coordination.store_request(request, ttl_seconds=60)
    owner.pending_requests[request.id] = request
    owner.request_tenants[request.id] = require_resolved_tenant_name()
    owner.response_futures[request.id] = future

    outcomes = await asyncio.gather(
        first_responder.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.APPROVED,
            approver_id="auth0|alice",
        ),
        second_responder.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.DENIED,
            approver_id="auth0|alice",
        ),
    )

    assert outcomes.count(ApprovalDecisionOutcome.ACCEPTED) == 1
    assert outcomes.count(ApprovalDecisionOutcome.REJECTED) == 1
    raw_winner = fake_redis.values[owner.redis_coordination.response_key(request.id, "approval-unit-tenant")]
    winning_response = owner.redis_coordination.decode_response(request.id, raw_winner)

    await owner._resolve_request(request, winning_response)

    assert future.result().status == winning_response.status
    assert store[request.id].state["status"] == winning_response.status.value


@pytest.mark.asyncio
async def test_accepted_remote_response_retries_durable_write_before_releasing_waiter(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    owner = ApprovalManager()
    responder = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()
    original_persist_response_state = owner._persist_response_state
    persistence_attempts = 0

    async def _redis():
        return fake_redis

    async def _flaky_persist_response_state(persisted_request, response):
        nonlocal persistence_attempts
        persistence_attempts += 1
        if persistence_attempts == 1:
            raise RuntimeError("database unavailable")
        return await original_persist_response_state(persisted_request, response)

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(owner, "_persist_response_state", _flaky_persist_response_state)

    future = await owner.register_pending_request(request)
    outcome = await responder.respond_to_approval(
        request_id=request.id,
        status=ApprovalStatus.APPROVED,
        approver_id="auth0|alice",
    )
    response = await asyncio.wait_for(future, timeout=1)

    assert outcome == ApprovalDecisionOutcome.ACCEPTED
    assert response.status == ApprovalStatus.APPROVED
    assert persistence_attempts >= 2
    assert store[request.id].state["status"] == ApprovalStatus.APPROVED.value
    await owner.cleanup_request(request.id)


@pytest.mark.asyncio
async def test_accepted_remote_response_never_releases_waiter_when_durable_write_keeps_failing(monkeypatch):
    install_approval_artifact_store(monkeypatch)
    owner = ApprovalManager()
    responder = ApprovalManager()
    request = _approval_request()
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    async def _fail_persist_response_state(_request, _response):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(owner, "_persist_response_state", _fail_persist_response_state)

    future = await owner.register_pending_request(request)
    outcome = await responder.respond_to_approval(
        request_id=request.id,
        status=ApprovalStatus.APPROVED,
        approver_id="auth0|alice",
    )

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(future), timeout=0.02)
    assert outcome == ApprovalDecisionOutcome.ACCEPTED
    assert future.done() is False

    future.cancel()
    await owner.cleanup_request(request.id)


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
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)

    future = await owner.register_pending_request(request)
    coordinator_task = owner.redis_coordination.task
    assert coordinator_task is not None
    try:
        for _ in range(20):
            if await fake_redis.exists(owner.redis_coordination.request_key(request.id, "approval-unit-tenant")):
                break
            await asyncio.sleep(0.001)
        else:
            raise AssertionError("approval request was not mirrored to Redis")

        cancelled = await responder.cancel_approval(
            request.id,
            reason="user cancelled",
            canceller_id="auth0|alice",
        )

        assert cancelled == ApprovalDecisionOutcome.ACCEPTED
        response = await asyncio.wait_for(future, timeout=1)
        assert response.status == ApprovalStatus.CANCELLED
        assert response.reason == "user cancelled"
        assert store[request.id].state["status"] == ApprovalStatus.CANCELLED.value
        assert "cancelled_at" in store[request.id].state
    finally:
        if not coordinator_task.done():
            coordinator_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await coordinator_task
        await owner._cleanup_request(request.id)


@pytest.mark.asyncio
async def test_cancel_without_live_waiter_marks_durable_request_orphaned(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()

    async def _no_redis():
        return None

    _disable_distributed_coordination(monkeypatch)
    monkeypatch.setattr("agentflow_core.tools.approval_manager.get_shared_redis", _no_redis)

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
async def test_request_approval_task_cancellation_cleans_up_non_durable_waiter(monkeypatch):
    manager = ApprovalManager()
    request = _approval_request().model_copy(update={"conversation_id": None})

    async def _no_redis():
        return None

    _disable_distributed_coordination(monkeypatch)
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _no_redis)

    task = asyncio.create_task(manager.request_approval(request))
    for _ in range(20):
        if request.id in manager.pending_requests:
            break
        await asyncio.sleep(0.001)
    else:
        raise AssertionError("approval request was not registered as pending")

    waiter = manager.response_futures[request.id]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert waiter.cancelled()
    assert request.id not in manager.response_futures
    assert request.id not in manager.pending_requests


@pytest.mark.asyncio
async def test_cleanup_expired_requests_ignores_in_memory_requests_from_other_tenants(monkeypatch):
    manager = ApprovalManager()
    now = datetime.now(timezone.utc)
    request = _approval_request().model_copy(
        update={
            "id": "approval_tenant_b",
            # Conversation-less, so it lives only in this process and the tenant check is the manager's own.
            "conversation_id": None,
            "timestamp": now - timedelta(minutes=10),
            "expires_at": now - timedelta(minutes=1),
        }
    )
    future = asyncio.get_running_loop().create_future()
    manager.pending_requests[request.id] = request
    manager.request_tenants[request.id] = require_resolved_tenant_name()
    manager.response_futures[request.id] = future
    manager.request_tenants[request.id] = "tenant_b"

    async def _no_stored_pending(**kwargs):  # noqa: ARG001
        return PendingApprovalPage(approvals=[], total=0, expired=0)

    monkeypatch.setattr(
        "agentflow_core.artifacts.artifact_service.ArtifactService.list_pending_approval_requests",
        _no_stored_pending,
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

    _disable_distributed_coordination(monkeypatch)
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _no_redis)

    await manager._ensure_persisted_request(request)

    orphaned = await manager.cleanup_orphaned_requests()

    assert orphaned == 1
    assert store[request.id].state["status"] == ApprovalStatus.ORPHANED.value


@pytest.mark.asyncio
async def test_cleanup_orphaned_requests_batches_lease_checks_and_orphan_claims(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    live_request = _approval_request()
    orphaned_request = _approval_request().model_copy(
        update={
            "id": "approval_2",
            "timestamp": datetime.now(timezone.utc) - timedelta(minutes=10),
        }
    )
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    configure_process_settings(monkeypatch, WEB_CONCURRENCY="2")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    await manager._ensure_persisted_request(live_request)
    await manager._ensure_persisted_request(orphaned_request)
    await fake_redis.setex(
        manager.redis_coordination.request_key(live_request.id, "approval-unit-tenant"),
        300,
        live_request.model_dump_json(),
    )

    orphaned = await manager.cleanup_orphaned_requests()

    assert orphaned == 1
    assert fake_redis.pipeline_execute_calls == 2
    assert store[live_request.id].state["status"] == ApprovalStatus.PENDING.value
    assert store[orphaned_request.id].state["status"] == ApprovalStatus.ORPHANED.value


@pytest.mark.asyncio
async def test_cleanup_orphaned_requests_skips_when_configured_redis_is_unavailable(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request()

    async def _no_redis():
        return None

    monkeypatch.setattr(approval_manager_module.config_settings, "REDIS_URL", "redis://redis.example.test:6379/0")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _no_redis)

    await manager._ensure_persisted_request(request)

    orphaned = await manager.cleanup_orphaned_requests()

    assert orphaned == 0
    assert store[request.id].state["status"] == ApprovalStatus.PENDING.value


@pytest.mark.asyncio
async def test_multi_worker_cleanup_orphans_stale_request_after_owner_lease_expires(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request().model_copy(update={"timestamp": datetime.now(timezone.utc) - timedelta(minutes=10)})
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    configure_process_settings(monkeypatch, WEB_CONCURRENCY="2")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)

    await manager._ensure_persisted_request(request)

    orphaned = await manager.cleanup_orphaned_requests()

    assert orphaned == 1
    assert store[request.id].state["status"] == ApprovalStatus.ORPHANED.value


@pytest.mark.asyncio
async def test_orphan_cleanup_does_not_overwrite_completed_decision(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request().model_copy(update={"timestamp": datetime.now(timezone.utc) - timedelta(minutes=10)})
    fake_redis = _FakeApprovalRedis()

    async def _redis():
        return fake_redis

    async def _stale_pending_snapshot(*, include_expired=False):  # noqa: ARG001
        return [request]

    configure_process_settings(monkeypatch, WEB_CONCURRENCY="2")
    monkeypatch.setattr(approval_manager_module, "get_shared_redis", _redis)
    monkeypatch.setattr(manager, "get_pending_approvals", _stale_pending_snapshot)

    await manager._ensure_persisted_request(request)
    store[request.id].state = {
        **store[request.id].state,
        "status": ApprovalStatus.APPROVED.value,
        "approver": "auth0|alice",
        "reason": None,
        "modified_arguments": None,
        "responded_at": datetime.now(timezone.utc).isoformat(),
        "response_time_seconds": 1.0,
        "escalated": False,
    }

    orphaned = await manager.cleanup_orphaned_requests()

    assert orphaned == 0
    assert store[request.id].state["status"] == ApprovalStatus.APPROVED.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,expected",
    [(ApprovalStatus.ORPHANED, None), (ApprovalStatus.TIMEOUT, 30.0), (ApprovalStatus.CANCELLED, 30.0)],
)
async def test_delayed_cleanup_does_not_persist_discovery_time_as_approval_wait(monkeypatch, status, expected):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    request = _approval_request(timeout_seconds=30)
    request.timestamp = datetime(2026, 11, 16, tzinfo=timezone.utc)
    request.expires_at = request.timestamp + timedelta(seconds=30)
    response = ApprovalResponse(
        request_id=request.id, status=status, approver="system", timestamp=request.timestamp + timedelta(hours=6)
    )
    await manager._resolve_request(request, response)
    assert store[request.id].state["response_time_seconds"] == expected
    assert (await ArtifactService.get_approval_response(request.id)).response_time_seconds == expected


async def test_local_approval_lookup_requires_canonical_tenant_and_preserves_standalone(monkeypatch):
    from agentflow_core.config.settings import settings

    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    _disable_distributed_coordination(monkeypatch)

    async def no_redis():
        return None

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", no_redis)
    request = _approval_request()
    async with tenant_context("tenant_b"):
        future = await manager.register_pending_request(request)
    # A standalone operator's configured database is tenant_a, not a wildcard over cached waiters.
    set_current_tenant(None)
    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "configured")
    monkeypatch.setenv("TENANT", "tenant_a")
    with pytest.raises(ValueError, match="already bound to another tenant"):
        await manager.register_pending_request(request)
    with pytest.raises(ApprovalNotFoundError):
        await manager.cleanup_request(request.id)

    # Isolate the actual in-process fast path from the fixture's durable store.
    async def absent(*args, **kwargs):
        return None

    monkeypatch.setattr(ArtifactService, "get_approval_request", absent)
    assert await manager.get_approval_request(request.id) is None
    assert not future.done()
    monkeypatch.setenv("TENANT", "tenant_b")
    assert await manager.get_approval_request(request.id) is request
    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "context")
    with pytest.raises(RuntimeError, match="tenant"):
        await manager.get_approval_request(request.id)
    assert store[request.id].state["status"] == "pending"
    async with tenant_context("tenant_b"):
        await manager.cleanup_request(request.id)


async def test_shared_approval_poller_settles_each_request_under_its_own_tenant(monkeypatch):
    from agentflow_core.context.tool_context import get_auth_principal, service_principal_context

    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    redis = _FakeApprovalRedis()

    async def get_redis():
        return redis

    monkeypatch.setattr(approval_manager_module, "get_shared_redis", get_redis)
    monkeypatch.setattr(manager.redis_coordination, "start", lambda: None)
    monkeypatch.setattr(approval_redis_module.settings, "APPROVAL_REDIS_POLL_INTERVAL_SECONDS", 0.001)
    requests = [
        (_approval_request().model_copy(update={"id": "approval_" + tenant}), tenant)
        for tenant in ("tenant_a", "tenant_b")
    ]
    futures = []
    for request, tenant in requests:
        async with tenant_context(tenant):
            with service_principal_context(tenant):
                futures.append(await manager.register_pending_request(request))
        response = _approval_response().model_copy(update={"request_id": request.id})
        redis.values[manager.redis_coordination.response_key(request.id, tenant)] = response.model_dump_json()

    seen = []
    persist = manager._persist_response_state

    async def persist_in_bound_tenant(request, response):
        principal = get_auth_principal()
        seen.append((request.id, require_resolved_tenant_name(), principal.tenant_name))
        return await persist(request, response)

    monkeypatch.setattr(manager, "_persist_response_state", persist_in_bound_tenant)
    async with tenant_context("tenant_a"):
        with service_principal_context("tenant_a"):
            await asyncio.wait_for(manager.redis_coordination.run(), timeout=1)
            assert require_resolved_tenant_name() == get_auth_principal().tenant_name == "tenant_a"
    assert seen == [(request.id, tenant, tenant) for request, tenant in requests]
    assert [future.result().status for future in futures] == [ApprovalStatus.APPROVED] * 2
    for request, tenant in requests:
        assert store[request.id].state["status"] == "approved"
        async with tenant_context(tenant):
            await manager.cleanup_request(request.id)
