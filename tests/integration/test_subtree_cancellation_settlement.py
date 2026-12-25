"""Subtree Stop settles only on observed inactivity, defers on anything unknown, and never gates foreground chat.

Real PostgreSQL, Redis (made unavailable for real by pointing at a closed port), batch jobs and a
SIGKILLed worker process; only the provider SDK is substituted.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextlib
from dataclasses import replace
import json
import os
import signal
import subprocess
import sys
import time
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.batch import subtree_cancellation
from agentflow_core.cancellation import (
    OperationCancelled,
    cancelled_outcome,
    deregister_call,
    is_call_active,
    wait_for_call_inactive,
)
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.config import settings as config_settings
from agentflow_core.context.call_registration import register_call
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.migration_models import ClientRequestCancellationFence
from agentflow_core.execution_contract import TERMINAL_OUTCOME_INCOMPLETE, TERMINAL_OUTCOME_USER_STOPPED
from agentflow_core.utils import redis_pool
from agentflow_core.workers.agent_jobs import process_async_job
from tests.integration.conftest import CompletionIntent
from tests.integration.test_background_completion_coalescing import make_runnable
from tests.integration.test_root_background_cancellation import background_child, live_call, statuses

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def run_job(state: CompletionIntent, job_id: str) -> None:
    """One attempt, as the batch worker dispatches it (in its own context copy)."""
    async with get_async_session() as session:
        config = (
            await session.execute(sa.text("SELECT metadata->'config' FROM batch_jobs WHERE id=:id"), {"id": job_id})
        ).scalar_one()
    payload = {"operation": subtree_cancellation.SUBTREE_CANCELLATION_OPERATION, **config}
    await asyncio.create_task(
        process_async_job(job_id, request_payload=payload, tenant_id=state.tenant, user_id=state.owner)
    )


async def stop_subtree(state: CompletionIntent, parent_call_id: str) -> str:
    """Commit and run one subtree Stop attempt; returns its job id."""
    async with get_async_session() as session, session.begin():
        job_id, _payload = await subtree_cancellation.enqueue_subtree_cancellation_job_in_session(
            session,
            tenant_id=state.tenant,
            user_id=state.owner,
            conversation_id=state.cid,
            parent_call_id=parent_call_id,
        )
    await run_job(state, job_id)
    return job_id


async def job_row(job_id: str) -> sa.Row:
    async with get_async_session() as session:
        return (
            await session.execute(
                sa.text("SELECT status, run_after, failed_attempts, error FROM batch_jobs WHERE id=:id"),
                {"id": job_id},
            )
        ).one()


@contextlib.contextmanager
def redis_unavailable(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A configured Redis that refuses every connection, as during an outage."""
    original = config_settings.settings.REDIS_URL
    monkeypatch.setattr(config_settings.settings, "REDIS_URL", "redis://127.0.0.1:1/0")
    redis_pool.reset_shared_redis()
    try:
        yield
    finally:
        monkeypatch.setattr(config_settings.settings, "REDIS_URL", original)
        redis_pool.reset_shared_redis()


async def test_settlement_waits_for_a_lingering_call_and_defers_one_that_never_stops(completion_intent, monkeypatch):
    """Fails if settlement polls once without waiting, or confirms Stop while a descendant still runs."""
    state = completion_intent
    manager_call, _manager_job = await background_child(state)
    lingering_call, lingering_job = await background_child(state, parent_call_id=manager_call, depth=2)
    worker = await live_call(state, lingering_job, linger=1.0)

    started = time.monotonic()
    job_id = await stop_subtree(state, manager_call)

    assert time.monotonic() - started >= 1.0
    assert (await job_row(job_id)).status == "completed"
    assert await worker == TERMINAL_OUTCOME_USER_STOPPED
    assert await statuses(lingering_job) == {lingering_job: "cancelled"}

    _stuck_call, stuck_job = await background_child(state, parent_call_id=manager_call, depth=2)
    stuck = await register_call(stuck_job, tenant=state.tenant, user_id=state.owner, require_distributed=True)
    monkeypatch.setattr(subtree_cancellation, "SUBTREE_SETTLE_TIMEOUT_SECONDS", 0.5)
    try:
        job_id = await stop_subtree(state, manager_call)
        row = await job_row(job_id)
        assert (row.status, row.failed_attempts, row.run_after is not None) == ("queued", 0, True)
        assert stuck.is_set() and cancelled_outcome(stuck) == TERMINAL_OUTCOME_USER_STOPPED
    finally:
        await deregister_call(stuck_job)
    await make_runnable(job_id)
    await run_job(state, job_id)
    assert (await job_row(job_id)).status == "completed"


async def test_queued_stop_outlives_deletion_of_its_agent(completion_intent):
    state = completion_intent
    manager_call, manager_job = await background_child(state)
    _child_call, child_job = await background_child(state, parent_call_id=manager_call, depth=2)
    async with get_async_session() as session, session.begin():
        job_id, _payload = await subtree_cancellation.enqueue_subtree_cancellation_job_in_session(
            session,
            tenant_id=state.tenant,
            user_id=state.owner,
            conversation_id=state.cid,
            parent_call_id=manager_call,
        )

    await AgentCatalogStore(await get_database()).delete_agent(state.agent_id)
    await run_job(state, job_id)

    assert (await job_row(job_id)).status == "completed"
    assert await statuses(manager_job, child_job) == {manager_job: "processing", child_job: "cancelled"}


async def test_redis_outage_defers_background_stop_and_leaves_foreground_calls_running(completion_intent, monkeypatch):
    """Fails if an outage hangs settlement, reads as inactive, admits an invisible background call, or blocks chat."""
    state = completion_intent
    manager_call, _manager_job = await background_child(state)
    child_call, child_job = await background_child(state, parent_call_id=manager_call, depth=2)
    foreground_call = f"foreground_{uuid.uuid4().hex}"
    background_call = f"background_{uuid.uuid4().hex}"

    with redis_unavailable(monkeypatch):
        foreground = await register_call(foreground_call, tenant=state.tenant, user_id=state.owner)
        background = await register_call(
            background_call, tenant=state.tenant, user_id=state.owner, require_distributed=True
        )
        try:
            assert not foreground.is_set()
            assert background.is_set() and cancelled_outcome(background) == TERMINAL_OUTCOME_INCOMPLETE
        finally:
            await deregister_call(foreground_call)
            await deregister_call(background_call)

        with pytest.raises(OperationCancelled) as unknown:
            await wait_for_call_inactive(child_call, timeout=0.2, require_visibility=True)
        assert unknown.value.terminal_outcome == TERMINAL_OUTCOME_INCOMPLETE

        started = time.monotonic()
        job_id = await stop_subtree(state, manager_call)
        assert time.monotonic() - started < subtree_cancellation.SUBTREE_SETTLE_TIMEOUT_SECONDS
        row = await job_row(job_id)
        assert (row.status, row.failed_attempts, row.run_after is not None) == ("queued", 0, True)

    await make_runnable(job_id)
    await run_job(state, job_id)
    assert (await job_row(job_id)).status == "completed"
    assert await statuses(child_job) == {child_job: "cancelled"}


async def test_sigkilled_worker_lease_expires_so_stop_settles_without_it(completion_intent):
    """Fails if a killed replica's activity outlives its lease, leaving remote Stop unable ever to settle."""
    state = completion_intent
    manager_call, _manager_job = await background_child(state)
    orphan_call, orphan_job = await background_child(state, parent_call_id=manager_call, depth=2)
    holder = subprocess.Popen(  # noqa: S603 — fixed interpreter and test module
        [sys.executable, "-m", "tests.fixtures.leased_call_holder", orphan_call, state.tenant, state.owner, "2"],
        env={**os.environ, "REDIS_URL": config_settings.settings.REDIS_URL or ""},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        line = await asyncio.wait_for(asyncio.to_thread(holder.stdout.readline), timeout=60)  # type: ignore[union-attr]
        assert line.strip() == "registered"
        assert await is_call_active(orphan_call)
        holder.send_signal(signal.SIGKILL)  # no finalizer or deregistration runs
        holder.wait(timeout=10)

        job_id = await stop_subtree(state, manager_call)

        assert (await job_row(job_id)).status == "completed"
        assert not await is_call_active(orphan_call)
        assert await statuses(orphan_job) == {orphan_job: "cancelled"}
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=10)


async def test_client_stop_recovers_killed_producer_without_inventing_its_cleanup(funded_agent_runtime, monkeypatch):
    """A lost Redis registration cannot bypass a live PG owner; a killed owner can eventually settle."""
    from sqlalchemy.engine import make_url

    from agentflow_core.batch.client_request_cancellation import cancel_client_request_scope
    from agentflow_core.cancellation import _active_key
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.execution.runtime_partition import bound_scope_partition

    state = funded_agent_runtime
    with bound_scope_partition(None):
        conversation = await ConversationService.create_conversation(owner_user_id=state.owner, agent_id=state.agent_id)
        state = replace(state, cid=conversation.id, partition=None)
        holder = subprocess.Popen(  # noqa: S603 — fixed interpreter and owned fixture module
            [
                sys.executable,
                "-m",
                "tests.fixtures.client_request_producer_holder",
                state.tenant,
                state.owner,
                state.cid,
                state.agent_id,
            ],
            env={
                **os.environ,
                "TENANT": state.tenant,
                "REDIS_URL": config_settings.settings.REDIS_URL,
                "DATABASE_URL": make_url(os.environ["DATABASE_URL"])
                .set(database=state.tenant)
                .render_as_string(hide_password=False),
            },
            stdout=subprocess.PIPE,
            text=True,
        )
        try:

            async def ready():
                while line := await asyncio.to_thread(holder.stdout.readline):
                    if line.startswith('{"scope_id":'):
                        return json.loads(line)
                raise AssertionError(f"Producer exited before admission: {holder.poll()}")

            source = await asyncio.wait_for(ready(), timeout=60)

            async def stop():
                return await cancel_client_request_scope(
                    client_call_id=source["client_call_id"],
                    scope_id=source["scope_id"],
                    execution_principal_id=state.owner,
                    authority="owner",
                )

            async def evidence():
                async with get_async_session() as session:
                    return (
                        await session.execute(
                            sa.text(
                                "SELECT drained_at, producer_recovered_at, stop_job_id, stop_confirmed_at "
                                "FROM client_request_execution_admissions WHERE fence_id=:id"
                            ),
                            {"id": source["scope_id"]},
                        )
                    ).one()

            # Redis data loss while the actual producer still owns PG authority
            # must not manufacture a recovery, even with a terminal run row.
            redis = await redis_pool.get_shared_redis()
            await redis.delete(_active_key(source["root"]))
            receipt = await stop()
            job_id = (await evidence()).stop_job_id
            await run_job(state, job_id)
            assert (await stop()).status == "STOPPING"
            row = await evidence()
            assert (row.drained_at, row.producer_recovered_at, row.stop_confirmed_at) == (None, None, None)
            assert (await job_row(job_id)).status == "queued"

            holder.send_signal(signal.SIGKILL)
            holder.wait(timeout=10)
            # Synchronize to actual PG authority expiry, without changing its clock or lease.
            async with asyncio.timeout(10):
                while True:
                    async with get_async_session() as session:
                        live = await session.scalar(
                            sa.text(
                                "SELECT expires_at > clock_timestamp() FROM conversation_root_turn_leases "
                                "WHERE conversation_id=:id"
                            ),
                            {"id": state.cid},
                        )
                    if not live:
                        break
                    await asyncio.sleep(0.05)

            with redis_unavailable(monkeypatch):
                await make_runnable(job_id)
                await run_job(state, job_id)
                receipt = await stop()
                assert (receipt.status, receipt.confirmed) == ("UNKNOWN", False)
                assert (await evidence()).producer_recovered_at is None

            await make_runnable(job_id)
            await run_job(state, job_id)
            assert (await job_row(job_id)).status == "completed"
            receipt = await stop()
            assert (receipt.status, receipt.confirmed, receipt.execution_actor.user_id) == (
                "STOPPED",
                True,
                state.owner,
            )
            row = await evidence()
            assert row.drained_at is None
            assert row.producer_recovered_at is not None and row.stop_confirmed_at is not None
            assert (await stop()).status == "STOPPED"
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=10)
            await ConversationStore(await get_database()).delete_conversation(state.cid)


async def test_stop_recovers_admission_lost_before_execution_and_permanently_suppresses_it(funded_agent_runtime):
    """A crash between durable admission and registration cannot strand Stop or admit later work."""
    from agentflow_core.batch.client_request_cancellation import (
        ClientRequestSuppressed,
        admit_client_request_root,
        begin_client_request_execution,
        cancel_client_request_scope,
        prepare_client_request_scope,
    )
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.execution.runtime_partition import bound_scope_partition

    state = funded_agent_runtime
    with bound_scope_partition(None):
        conversation = await ConversationService.create_conversation(owner_user_id=state.owner, agent_id=state.agent_id)
        correlation = f"client_{uuid.uuid4().hex}"
        prepared = await prepare_client_request_scope(correlation)
        try:
            admission = await admit_client_request_root(
                client_call_id=correlation,
                scope_id=prepared.scope_id,
                conversation_id=conversation.id,
                root_call_id=f"agent_{uuid.uuid4().hex}",
                agent_id=state.agent_id,
            )
            # The actual admission committed; the producer never registered or crossed begin.
            receipt = await cancel_client_request_scope(
                client_call_id=correlation,
                scope_id=prepared.scope_id,
                execution_principal_id=state.owner,
                authority="owner",
            )
            assert (receipt.status, receipt.confirmed) == ("STOPPED", True)
            with pytest.raises(ClientRequestSuppressed):
                await begin_client_request_execution(admission)
            async with get_async_session() as session:
                fence = await session.get(ClientRequestCancellationFence, prepared.scope_id)
                assert fence is not None
                assert (fence.stop_requested_by_user_id, fence.stop_authority) == (state.owner, "owner")
                row = (
                    await session.execute(
                        sa.text(
                            "SELECT execution_started_at, drained_at, producer_recovered_at, "
                            "stop_confirmed_at, stop_job_id "
                            "FROM client_request_execution_admissions WHERE id=:id"
                        ),
                        {"id": admission.id},
                    )
                ).one()
            assert (row.execution_started_at, row.drained_at, row.stop_job_id) == (None, None, None)
            assert row.producer_recovered_at is not None and row.stop_confirmed_at is not None
        finally:
            await ConversationStore(await get_database()).delete_conversation(conversation.id)
