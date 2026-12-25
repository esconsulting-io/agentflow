"""Shared-worker admission and fail-closed lease loss against real Redis."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
import multiprocessing
from multiprocessing.connection import Connection
import os
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from agentflow_core.config import settings
from agentflow_core.execution import tool_concurrency as capacity
from agentflow_core.models.executable import EventType
from agentflow_core.tools.progress import ToolProgress
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from tests.fixtures.redis_scripts import RegisteredScriptRedis
from tests.fixtures.tool_concurrency import ObservedRedis, slot_worker

pytestmark = pytest.mark.integration


@pytest.fixture
async def shared_capacity(monkeypatch):
    url = os.environ.get("BUDGET_TEST_REDIS_URL")
    assert url, "BUDGET_TEST_REDIS_URL is required for shared tool-capacity verification"
    client = Redis.from_url(url, decode_responses=True)
    await client.ping()
    tenant = f"tool-capacity-{uuid4()}"
    monkeypatch.setattr(settings.settings, "REDIS_URL", url)
    monkeypatch.setattr(settings.settings, "TOOL_ROOT_CONCURRENCY_LIMIT", 1)
    monkeypatch.setattr(settings.settings, "TOOL_TENANT_CONCURRENCY_LIMIT", 1)

    async def get_redis():
        return client

    monkeypatch.setattr(capacity, "get_shared_redis", get_redis)
    try:
        yield client, tenant, url
    finally:
        for identity in (tenant, tenant + "-other"):
            segment = hashlib.sha256(identity.encode()).hexdigest()
            keys = [key async for key in client.scan_iter(match=f"agentflow:tool_slots:{{{segment}}}:*")]
            if keys:
                await client.delete(*keys)
        await client.aclose()


async def _receive(pipe: Connection):
    assert await asyncio.to_thread(pipe.poll, 20), "Worker did not report its admission outcome"
    return pipe.recv()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["root", "tenant"])
async def test_independent_workers_obey_shared_caps_without_blocking_unrelated_scopes(
    shared_capacity, monkeypatch, scope
):
    _client, tenant, url = shared_capacity
    limits = (1, 2) if scope == "root" else (2, 1)
    monkeypatch.setattr(settings.settings, "TOOL_ROOT_CONCURRENCY_LIMIT", limits[0])
    monkeypatch.setattr(settings.settings, "TOOL_TENANT_CONCURRENCY_LIMIT", limits[1])
    root = str(uuid4())
    context = multiprocessing.get_context("spawn")
    workers = []

    def start(worker_tenant, worker_root):
        parent, child = context.Pipe()
        process = context.Process(target=slot_worker, args=(url, worker_tenant, worker_root, limits, child))
        process.start()
        child.close()
        workers.append((process, parent))
        return parent

    try:
        async with capacity.tool_operation_slot(
            tenant_id=tenant, root_call_id=root, call_id=str(uuid4()), tool_name="holder", cancellation_token=None
        ):
            blocked = start(tenant, root if scope == "root" else str(uuid4()))
            assert await _receive(blocked) == "waiting"
            independent = start(tenant if scope == "root" else tenant + "-other", str(uuid4()))
            assert await _receive(independent) == "entered"
            independent.send("release")
            assert await _receive(independent) == "released"
        assert await _receive(blocked) == "entered"
        blocked.send("release")
        assert await _receive(blocked) == "released"
        for process, _pipe in workers:
            await asyncio.to_thread(process.join, 10)
            assert process.exitcode == 0
    finally:
        for process, pipe in workers:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 5)
            pipe.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["evicted", "exclusive_evicted", "redis_unavailable"])
async def test_lease_loss_drains_a_stream_even_while_its_consumer_is_paused(shared_capacity, monkeypatch, failure):
    client, tenant, _url = shared_capacity
    root = str(uuid4())
    renew = asyncio.Event()
    entered = asyncio.Event()
    consumer_paused = asyncio.Event()
    resume_consumer = asyncio.Event()
    drained = asyncio.Event()
    never = asyncio.Event()
    effects = []
    real_sleep = asyncio.sleep
    unavailable = False

    class RedisFault(RegisteredScriptRedis):
        async def eval(self, script, *args):
            if script == capacity._RENEW and unavailable:
                raise ConnectionError("injected renewal outage")
            return await client.eval(script, *args)

    async def get_redis():
        return RedisFault()

    monkeypatch.setattr(capacity, "get_shared_redis", get_redis)

    async def controlled_sleep(delay, result=None):
        if delay == capacity._RENEW_SECONDS:
            await renew.wait()
            return result
        return await real_sleep(delay, result)

    monkeypatch.setattr(capacity.asyncio, "sleep", controlled_sleep)

    async def stream():
        try:
            effects.append("action_performed")
            yield ToolProgress(phase="working", status="Operation entered")
            entered.set()
            await never.wait()
            yield {"status": "must_not_complete"}
        finally:
            drained.set()

    instance = Tool(name="stream", description="Stream until cancelled", func=stream, auth="service")
    events = []

    async def collect():
        async for event in instance.run(
            "{}", runtime=build_tool_runtime_context(call_id=str(uuid4()), root_call_id=root, tenant_id=tenant)
        ):
            events.append(event)
            if event.metadata and event.metadata.content_type == "tool_progress":
                consumer_paused.set()
                await resume_consumer.wait()

    task = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await asyncio.wait_for(consumer_paused.wait(), timeout=5)
        segment = hashlib.sha256(tenant.encode()).hexdigest()
        keys = [key async for key in client.scan_iter(match=f"agentflow:tool_slots:{{{segment}}}:*")]
        if failure == "evicted":
            assert keys
            await client.delete(*keys)
        elif failure == "exclusive_evicted":
            exclusive = [key for key in keys if key.endswith(":exclusive")]
            assert len(exclusive) == 1
            await client.delete(*exclusive)
        else:
            unavailable = True
        renew.set()
        # Drain must not depend on the next consumer __anext__ call.
        await asyncio.wait_for(drained.wait(), timeout=5)
        resume_consumer.set()
        await asyncio.wait_for(task, timeout=5)
    finally:
        resume_consumer.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    assert effects == ["action_performed"]
    assert errors[0]["error_type"] == "TOOL_CAPACITY_LOST"
    assert errors[0]["retryable"] is False
    assert not any(event.content.get("result") == {"status": "must_not_complete"} for event in events)


@pytest.mark.asyncio
async def test_configured_redis_failure_refuses_operation_without_local_fallback(shared_capacity, monkeypatch):
    _client, tenant, _url = shared_capacity
    calls = 0

    class UnavailableRedis(RegisteredScriptRedis):
        async def eval(self, *_args):
            raise ConnectionError("injected Redis outage")

    async def unavailable():
        return UnavailableRedis()

    monkeypatch.setattr(capacity, "get_shared_redis", unavailable)

    async def operation():
        nonlocal calls
        calls += 1
        return "must not execute"

    instance = Tool(name="operation", description="Observe admission", func=operation, auth="service")
    events = [
        event
        async for event in instance.run(
            "{}",
            runtime=build_tool_runtime_context(call_id=str(uuid4()), root_call_id=str(uuid4()), tenant_id=tenant),
        )
    ]
    assert calls == 0
    (error,) = [event.content for event in events if event.type == EventType.ERROR]
    assert error["error_type"] == "TOOL_CAPACITY_UNAVAILABLE"
    assert error["retryable"] is True


@pytest.mark.asyncio
async def test_release_cleanup_failure_preserves_a_completed_tool_result(shared_capacity, monkeypatch):
    client, tenant, _url = shared_capacity
    effects = []

    class ReleaseUnavailable(RegisteredScriptRedis):
        async def eval(self, script, *args):
            if script == capacity._RELEASE:
                raise ConnectionError("injected release outage")
            return await client.eval(script, *args)

    async def get_redis():
        return ReleaseUnavailable()

    monkeypatch.setattr(capacity, "get_shared_redis", get_redis)

    async def operation():
        effects.append("action_performed")
        return {"receipt": "action_completed"}

    instance = Tool(name="operation", description="Complete an action", func=operation, auth="service")
    events = [
        event
        async for event in instance.run(
            "{}", runtime=build_tool_runtime_context(call_id=str(uuid4()), root_call_id=str(uuid4()), tenant_id=tenant)
        )
    ]
    assert effects == ["action_performed"]
    assert not [event.content for event in events if event.type == EventType.ERROR]
    assert next(event.content["result"] for event in events if event.type == EventType.END) == {
        "receipt": "action_completed"
    }


@pytest.mark.asyncio
async def test_cancellation_after_redis_admission_but_before_its_reply_releases_capacity(shared_capacity, monkeypatch):
    client, tenant, _url = shared_capacity
    committed = asyncio.Event()
    never = asyncio.Event()

    class LostReply(RegisteredScriptRedis):
        first_admission = True

        async def eval(self, script, *args):
            result = await client.eval(script, *args)
            if script == capacity._ACQUIRE and result == 1 and self.first_admission:
                self.first_admission = False
                committed.set()
                await never.wait()
            return result

    proxy = LostReply()

    async def get_redis():
        return proxy

    monkeypatch.setattr(capacity, "get_shared_redis", get_redis)
    calls = 0

    async def operation():
        nonlocal calls
        calls += 1
        return "completed"

    instance = Tool(name="operation", description="Observe admitted work", func=operation, auth="service")
    root = str(uuid4())
    token = asyncio.Event()

    async def run(cancellation_token):
        return [
            event
            async for event in instance.run(
                "{}",
                runtime=build_tool_runtime_context(
                    call_id=str(uuid4()), root_call_id=root, tenant_id=tenant, cancellation_token=cancellation_token
                ),
            )
        ]

    first = asyncio.create_task(run(token))
    try:
        await asyncio.wait_for(committed.wait(), timeout=5)
        token.set()
        events = await asyncio.wait_for(first, timeout=5)
        assert calls == 0
        assert (
            next(event for event in events if event.type == EventType.END).metadata.additional_data["terminal_outcome"]
            == "user_stopped"
        )
        events = await asyncio.wait_for(run(asyncio.Event()), timeout=5)
        assert not [event.content for event in events if event.type == EventType.ERROR]
        assert next(event.content["result"] for event in events if event.type == EventType.END) == "completed"
        assert calls == 1
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_expired_owner_can_neither_renew_nor_release_its_replacement(shared_capacity, monkeypatch):
    client, tenant, _url = shared_capacity
    root = str(uuid4())
    old = capacity._ToolSlot(tenant, root, "old", client)
    successor = capacity._ToolSlot(tenant, root, "successor", client)
    await old.acquire()
    try:
        for key in old.keys:
            await client.zadd(key, {old.owner: 0})
        await asyncio.wait_for(successor.acquire(), timeout=5)
        assert (
            await old.execute_script(capacity._RENEW, old.owner, capacity._LEASE_SECONDS, int(old.parallel_safe)) == 0
        )
        await old.release()
        waiting = asyncio.Event()
        observed = ObservedRedis(client, waiting.set)

        async def get_redis():
            return observed

        monkeypatch.setattr(capacity, "get_shared_redis", get_redis)
        effects = []

        async def contender():
            async with capacity.tool_operation_slot(
                tenant_id=tenant,
                root_call_id=root,
                call_id=str(uuid4()),
                tool_name="contender",
                cancellation_token=None,
            ):
                effects.append("admitted")

        task = asyncio.create_task(contender())
        queued = asyncio.create_task(waiting.wait())
        try:
            done, _ = await asyncio.wait({task, queued}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            assert queued in done, "Late release removed a replacement owner's capacity"
            assert effects == []
            await successor.release()
            await asyncio.wait_for(task, timeout=5)
            assert effects == ["admitted"]
        finally:
            queued.cancel()
            task.cancel()
            await asyncio.gather(task, queued, return_exceptions=True)
    finally:
        await old.release()
        await successor.release()


async def test_independent_workers_share_safe_reads_but_exclude_root_mutations(shared_capacity, monkeypatch):
    _client, tenant, url = shared_capacity
    limits = (4, 8)
    monkeypatch.setattr(settings.settings, "TOOL_ROOT_CONCURRENCY_LIMIT", limits[0])
    monkeypatch.setattr(settings.settings, "TOOL_TENANT_CONCURRENCY_LIMIT", limits[1])
    root = str(uuid4())
    context = multiprocessing.get_context("spawn")
    workers = []

    def start(parallel_safe, *, worker_root=root):
        parent, child = context.Pipe()
        process = context.Process(target=slot_worker, args=(url, tenant, worker_root, limits, child, parallel_safe))
        process.start()
        child.close()
        workers.append((process, parent))
        return parent

    async def release(pipe):
        pipe.send("release")
        assert await _receive(pipe) == "released"

    try:
        writer = start(False)
        assert await _receive(writer) == "entered"
        reader = start(True)
        assert await _receive(reader) == "waiting"
        unrelated = start(True, worker_root=str(uuid4()))
        assert await _receive(unrelated) == "entered"
        await release(unrelated)
        await release(writer)
        assert await _receive(reader) == "entered"
        await release(reader)

        first_read, second_read = start(True), start(True)
        assert await _receive(first_read) == "entered"
        assert await _receive(second_read) == "entered"
        writer = start(False)
        assert await _receive(writer) == "waiting"
        await release(first_read)
        await release(second_read)
        assert await _receive(writer) == "entered"
        await release(writer)
        for process, _pipe in workers:
            await asyncio.to_thread(process.join, 10)
            assert process.exitcode == 0
    finally:
        for process, pipe in workers:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 5)
            pipe.close()
