"""Actual optional Syncly provider composition: PG intents, GraphQL and disposable MySQL receipts."""

import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
from types import SimpleNamespace

import httpx
from pydantic import TypeAdapter
import pytest
import sqlalchemy as sa

from framework.batch import job_store
from framework.batch.processor import process_goal_timer_job
from framework.budget.providers import tenant_budget_context
from framework.context.tool_context import service_principal_context
from framework.database.connection import get_async_session
from framework.extensions.workflow_events import (
    WorkflowEventWaitCancellation,
    WorkflowEventWaitRequest,
    workflow_event_provider_registry,
)
from framework.goals.models import GoalContinuationCreate
from framework.services.goal_service import GoalService
from framework.services.goal_timer_jobs import goal_timer_job_id
from framework.services.goal_wait_setup import goal_wait_setup_job_id
from framework.services.goal_workflow_primitives import request_goal_workflow_primitive
from framework.workers.batch_worker import BatchJobWorker
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.integration import (
    test_atomic_goal_timer_wait as timer_fixture,
    test_durable_approval_dispatch as redis_fixture,
)

timer_goal = timer_fixture.timer_goal
restartable_redis = redis_fixture.restartable_redis

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.real_api]


@pytest.fixture
async def syncly_wait_api(monkeypatch, tmp_path):
    api_root = os.environ.get("AGENTFLOW_GOAL_API_WORKTREE")
    extension_root = os.environ.get("AGENTFLOW_GOAL_EXTENSION_WORKTREE")
    mysql_port = os.environ.get("AGENTFLOW_GOAL_MYSQL_PORT")
    mysql_container = os.environ.get("AGENTFLOW_GOAL_MYSQL_CONTAINER")
    if not all((api_root, extension_root, mysql_port, mysql_container)):
        pytest.skip("Requires the explicitly configured disposable Syncly API/provider composition")
    monkeypatch.syspath_prepend(extension_root)
    from syncly_agentflow_extensions.graphql import execution
    from syncly_agentflow_extensions.graphql.client import GraphQLClient
    from syncly_agentflow_extensions.providers.workflow_events import SynclyWorkflowEventProvider

    configure_test_internal_proxy(monkeypatch)
    monkeypatch.setenv("INTERNAL_API_TOKEN", "local-goal-provider-only")
    ready = tmp_path / "api.json"
    log = (tmp_path / "api.log").open("w")
    state = SimpleNamespace(process=None, client=None, database=None, url=None)

    async def start():
        ready.unlink(missing_ok=True)
        env = {
            **os.environ,
            "ENVIRONMENT": "test",
            "NODE_ENV": "test",
            "AWS_EC2_METADATA_DISABLED": "true",
            "GOAL_WAIT_FIXTURE": "loopback-only",
            "GOAL_WAIT_MYSQL_PORT": mysql_port,
            "GOAL_WAIT_FIXTURE_READY": str(ready),
            "GOAL_WAIT_KEEP_DATABASE": "true",
        }
        if state.database is not None:
            env["GOAL_WAIT_EXISTING_DATABASE"] = state.database
        state.process = subprocess.Popen(
            [
                os.environ.get("AGENTFLOW_GOAL_NODE_BINARY", "node"),
                "-r",
                "ts-node/register/transpile-only",
                "-r",
                "tsconfig-paths/register",
                "tests/fixtures/goalWaitApiServer.ts",
            ],
            cwd=api_root,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        # Cold ts-node compilation loads the production API graph before opening the listener.
        async with asyncio.timeout(90):
            while not ready.exists():
                if state.process.poll() is not None:
                    raise AssertionError((tmp_path / "api.log").read_text())
                await asyncio.sleep(0.05)
        receipt = json.loads(ready.read_text())
        state.database, state.url = receipt["database"], f"http://127.0.0.1:{receipt['port']}"
        monkeypatch.setenv("GRAPHQL_DEFAULT_URL", state.url + "/graphql")
        state.client = GraphQLClient()

    async def stop():
        if state.client is not None:
            await state.client._http_client.aclose()
        if state.process is not None and state.process.poll() is None:
            state.process.terminate()
            await asyncio.to_thread(state.process.wait, timeout=10)

    async def restart():
        await stop()
        await start()
        state.provider = SynclyWorkflowEventProvider()
        workflow_event_provider_registry.restore(state.provider)

    async def get_client():
        return state.client

    async def inspect():
        async with httpx.AsyncClient() as client:
            response = await client.get(
                state.url + "/__fixture/state", headers={"Authorization": "Bearer local-goal-provider-only"}
            )
        response.raise_for_status()
        return response.json()

    previous = workflow_event_provider_registry.snapshot()
    monkeypatch.setattr(execution, "get_graphql_client", get_client)
    try:
        await restart()
        state.restart, state.inspect = restart, inspect
        yield state
    finally:
        workflow_event_provider_registry.restore(previous)
        await stop()
        log.close()
        if state.database is not None:
            assert state.database.startswith("goal_wait_") and state.database.removeprefix("goal_wait_").isalnum()
            result = subprocess.run(
                [
                    "docker",
                    "exec",
                    "-e",
                    "MYSQL_PWD=local_goal_wait_only",
                    mysql_container,
                    "mysql",
                    "-uroot",
                    "-e",
                    f"DROP DATABASE `{state.database}`",
                ],
                capture_output=True,
                text=True,
            )
            assert result.returncode == 0, result.stderr


def _event_config():
    return {
        "waitType": "event",
        "source": "calendar",
        "eventType": "event_updated",
        "eventFilter": {"filters": [{"field": "objectId", "operator": "equals", "value": "event_1"}]},
    }


async def _saved_request(job_id):
    async with get_async_session() as session:
        raw = await session.scalar(
            sa.text("SELECT metadata #> '{config,request}' FROM batch_jobs WHERE id=:id"), {"id": job_id}
        )
    return TypeAdapter(WorkflowEventWaitRequest).validate_python(raw)


async def _worker(tenant, *, cancelled=False):
    worker = BatchJobWorker(tenant=tenant)
    try:
        await worker.poll()
        tasks = tuple(worker._async_job_tasks.values())
        assert tasks
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 15)
        if cancelled:
            assert len(outcomes) == 1 and isinstance(outcomes[0], asyncio.CancelledError)
        else:
            assert outcomes == [None]
    finally:
        await worker.shutdown_background_tasks()


async def test_external_setup_recovers_after_real_provider_acceptance_without_another_instance(
    timer_goal, restartable_redis, syncly_wait_api, processing_tenant, monkeypatch
):
    _db, owner, goal = timer_goal
    accepted = asyncio.Event()
    original_start = syncly_wait_api.provider.start_durable_external_wait

    async def lose_after_acceptance(request):
        await original_start(request)
        accepted.set()
        raise asyncio.CancelledError

    monkeypatch.setattr(syncly_wait_api.provider, "start_durable_external_wait", lose_after_acceptance)
    config = _event_config()
    payload = GoalContinuationCreate(
        goal_id=goal.goal.id,
        summary="Wait for the calendar update",
        actor_type="system",
        actor_id="durable_setup_test",
        idempotency_key="same-request",
        expected_event=config,
    )
    result = await request_goal_workflow_primitive(payload, primitive="wait_until", config=config, user_id=owner)
    job_id = goal_wait_setup_job_id(result.continuation.id)
    assert result.snapshot.goal.status == "waiting" and result.continuation.workflow_run_id is None
    assert (await syncly_wait_api.inspect())["instances"] == []
    await _worker(processing_tenant, cancelled=True)
    assert accepted.is_set()
    [remote] = (await syncly_wait_api.inspect())["instances"]
    assert remote["state"] == "RUNNING"
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text("UPDATE batch_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=:id"),
            {"id": job_id},
        )
    await restartable_redis()
    await syncly_wait_api.restart()
    assert await job_store.recover_stale_async_jobs(tenant_id=processing_tenant) == 1
    await _worker(processing_tenant)
    saved = await GoalService.get_continuation(result.continuation.id)
    assert saved.workflow_run_id == remote["uuid"]
    assert (await job_store.get_status(job_id))["status"] == "completed"
    [retained] = (await syncly_wait_api.inspect())["instances"]
    assert retained["uuid"] == remote["uuid"]
    repeated = await request_goal_workflow_primitive(payload, primitive="wait_until", config=config, user_id=owner)
    assert repeated.continuation.id == saved.id and repeated.continuation.workflow_run_id == remote["uuid"]
    request = await _saved_request(job_id)
    assert asdict(request)["user_id"] == owner


@pytest.mark.parametrize("stop_when", ["before_dispatch", "after_acceptance", "timer_after_acceptance"])
async def test_stopped_wait_blocks_a_delayed_provider_start(
    timer_goal, syncly_wait_api, processing_tenant, monkeypatch, stop_when
):
    _db, owner, goal = timer_goal
    config = _event_config()
    if stop_when == "timer_after_acceptance":
        config = {
            "branches": [
                {"id": "event", **config},
                {"id": "deadline", "waitType": "timer", "durationValue": 1, "durationUnit": "hours"},
            ]
        }
    result = await request_goal_workflow_primitive(
        GoalContinuationCreate(
            goal_id=goal.goal.id,
            summary="Wait unless stopped",
            actor_type="system",
            actor_id="durable_setup_stop",
            idempotency_key="stop-race",
            expected_event=config,
            wait_kind="wait_for_any" if "branches" in config else "wait_until",
            metadata={"waitSignature": {"config": config}},
        ),
        primitive="wait_for_any" if "branches" in config else "wait_until",
        config=config,
        user_id=owner,
    )
    request = await _saved_request(goal_wait_setup_job_id(result.continuation.id))
    original_start = syncly_wait_api.provider.start_durable_external_wait
    accepted, release = asyncio.Event(), asyncio.Event()

    async def pause_after_acceptance(request):
        handle = await original_start(request)
        accepted.set()
        await release.wait()
        return handle

    worker_task = None
    if stop_when != "before_dispatch":
        monkeypatch.setattr(syncly_wait_api.provider, "start_durable_external_wait", pause_after_acceptance)
        worker_task = asyncio.create_task(_worker(processing_tenant))
        await asyncio.wait_for(accepted.wait(), 15)
    try:
        if stop_when == "timer_after_acceptance":
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE batch_jobs SET run_after=clock_timestamp()-interval '1 second' WHERE id=:id"),
                    {"id": goal_timer_job_id(result.continuation.id, "deadline")},
                )
            woke = await process_goal_timer_job(
                job_id=goal_timer_job_id(result.continuation.id, "deadline"),
                goal_id=goal.goal.id,
                continuation_id=result.continuation.id,
                branch_id="deadline",
                wake_reason="timer_fired",
                wake_payload={"branch_id": "deadline", "purpose": "Wait unless stopped"},
            )
            assert woke is not None and woke.record is not None
            assert woke.record.event_type == "continuation_requested" and not woke.record.duplicate
        else:
            stopped = await GoalService.cancel_conversation_goal(goal.goal.conversation_id, user_id=owner)
            assert stopped.goal.status == "cancelled"
    finally:
        release.set()
        if worker_task is not None:
            await worker_task
    if stop_when == "before_dispatch":
        await _worker(processing_tenant)
    [receipt] = (await syncly_wait_api.inspect())["instances"]
    assert receipt["state"] == "CANCELED"
    before = await syncly_wait_api.inspect()
    # A delayed producer, including one whose previous response was lost, must
    # resolve the same terminal identity rather than enter another workflow.
    handle = await original_start(request)
    assert handle.workflow_run_id == receipt["uuid"]
    assert await syncly_wait_api.inspect() == before
    assert (await job_store.get_status(goal_wait_setup_job_id(result.continuation.id)))["status"] == "completed"


async def test_failed_external_wait_transaction_leaves_no_transport_or_setup_intent(
    timer_goal, syncly_wait_api, monkeypatch
):
    db, owner, goal = timer_goal
    config = {
        "branches": [
            {"id": "event", **_event_config()},
            {"id": "deadline", "waitType": "timer", "durationValue": 1, "durationUnit": "hours"},
        ]
    }
    payload = GoalContinuationCreate(
        goal_id=goal.goal.id,
        summary="One atomic external wait",
        actor_type="system",
        actor_id="setup_rollback",
        wait_kind="wait_for_any",
        idempotency_key="atomic-external",
        metadata={"waitSignature": {"config": config}},
    )
    original = GoalService._record_checkpoint_in_session

    async def fail_after_checkpoint(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("crash after checkpoint before commit")

    with monkeypatch.context() as fault:
        fault.setattr(GoalService, "_record_checkpoint_in_session", staticmethod(fail_after_checkpoint))
        with pytest.raises(RuntimeError, match="crash after checkpoint before commit"):
            await request_goal_workflow_primitive(payload, primitive="wait_for_any", config=config, user_id=owner)
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM goal_continuations WHERE goal_id=:id"), {"id": goal.goal.id}
            )
            == 0
        )
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM batch_jobs WHERE metadata #>> '{config,goal_id}'=:id"),
                {"id": goal.goal.id},
            )
            == 0
        )
    assert (await syncly_wait_api.inspect())["instances"] == []
    current = await GoalService.get_goal(goal.goal.id)
    assert current.goal.version == goal.goal.version and current.goal.status == "in_progress"
    result = await request_goal_workflow_primitive(payload, primitive="wait_for_any", config=config, user_id=owner)
    assert result.snapshot.goal.status == "waiting"
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM batch_jobs WHERE metadata #>> '{config,goal_id}'=:id"),
                {"id": goal.goal.id},
            )
            == 2
        )


async def test_provider_downgrade_parks_unknown_acceptance_without_legacy_replay(
    timer_goal, syncly_wait_api, processing_tenant, monkeypatch
):
    _db, owner, goal = timer_goal
    config = _event_config()
    result = await request_goal_workflow_primitive(
        GoalContinuationCreate(
            goal_id=goal.goal.id,
            summary="Keep ambiguous acceptance visible",
            actor_type="system",
            actor_id="provider_downgrade",
            idempotency_key="downgraded-provider",
            expected_event=config,
        ),
        primitive="wait_until",
        config=config,
        user_id=owner,
    )
    job_id = goal_wait_setup_job_id(result.continuation.id)
    request = await _saved_request(job_id)
    # The backing API accepted, but the producer died before recording the handle.
    accepted = await syncly_wait_api.provider.start_durable_external_wait(request)
    monkeypatch.setattr(syncly_wait_api.provider, "supports_durable_wait_setup", False)
    before = await syncly_wait_api.inspect()
    for attempt in range(3):
        if attempt:
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE batch_jobs SET run_after=clock_timestamp()-interval '1 second' WHERE id=:id"),
                    {"id": job_id},
                )
        await _worker(processing_tenant)
    assert (await job_store.get_status(job_id))["status"] == "failed"
    current = await GoalService.get_goal(goal.goal.id)
    assert current.goal.status == "blocked"
    continuation = await GoalService.get_continuation(result.continuation.id)
    assert continuation.workflow_run_id is None
    assert await syncly_wait_api.inspect() == before
    assert before["instances"][0]["uuid"] == accepted.workflow_run_id


@pytest.mark.parametrize("wait_type", ["event", "elapsed_date"])
async def test_versioned_provider_scopes_identity_and_rejects_changed_input(
    timer_goal, syncly_wait_api, processing_tenant, wait_type
):
    _db, owner, goal = timer_goal
    request = WorkflowEventWaitRequest(
        primitive="wait_until",
        continuation_id="gcont_same_opaque_request",
        idempotency_key="same-opaque-key",
        user_id=owner,
        summary="Tenant and goal scoped wait",
        config=(
            _event_config()
            if wait_type == "event"
            else {"waitType": "date", "targetDate": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()}
        ),
        metadata={"goalId": goal.goal.id},
    )
    first = await syncly_wait_api.provider.start_durable_external_wait(request)
    second = await syncly_wait_api.provider.start_durable_external_wait(
        replace(request, metadata={"goalId": goal.goal.id + "_different"})
    )
    with service_principal_context(
        processing_tenant + "_different", runtime_budget_context=tenant_budget_context(processing_tenant + "_different")
    ):
        third = await syncly_wait_api.provider.start_durable_external_wait(request)
    assert len({first.workflow_run_id, second.workflow_run_id, third.workflow_run_id}) == 3
    from framework.exceptions import ToolError

    with pytest.raises(ToolError, match="does not match requested primitive definition"):
        await syncly_wait_api.provider.start_durable_external_wait(replace(request, summary="Changed accepted input"))
    assert len((await syncly_wait_api.inspect())["instances"]) == 3
    await syncly_wait_api.provider.cancel_external_wait_setup(request)
    terminal = await syncly_wait_api.inspect()
    repeated = await syncly_wait_api.provider.start_durable_external_wait(request)
    assert repeated == first
    assert await syncly_wait_api.inspect() == terminal


async def test_legacy_generated_manual_entry_retains_active_only_deduplication(timer_goal, syncly_wait_api):
    _db, owner, goal = timer_goal
    request = WorkflowEventWaitRequest(
        primitive="wait_until",
        continuation_id="gcont_legacy",
        idempotency_key="legacy-key",
        user_id=owner,
        summary="Existing manual semantics",
        config=_event_config(),
        metadata={"goalId": goal.goal.id},
    )
    first = await syncly_wait_api.provider.start_external_wait(request)
    duplicate = await syncly_wait_api.provider.start_external_wait(request)
    assert first == duplicate
    await syncly_wait_api.provider.cancel_external_wait(
        WorkflowEventWaitCancellation(workflow_run_id=first.workflow_run_id, reason="Local compatibility check")
    )
    next_entry = await syncly_wait_api.provider.start_external_wait(request)
    assert next_entry.workflow_id == first.workflow_id and next_entry.workflow_run_id != first.workflow_run_id
    rows = (await syncly_wait_api.inspect())["instances"]
    assert [row["state"] for row in rows] == ["CANCELED", "RUNNING"]
