"""Subtree Stop settles only on observed inactivity, defers on anything unknown, and never gates foreground chat.

Real PostgreSQL, Redis (made unavailable for real by pointing at a closed port), batch jobs and a
SIGKILLed worker process; only the provider SDK is substituted.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextlib
import os
import signal
import subprocess
import sys
import time
import uuid

import pytest
import sqlalchemy as sa

from config import settings as config_settings
from framework.batch import subtree_cancellation
from framework.batch.processor import process_async_job
from framework.cancellation import (
    OperationCancelled,
    cancelled_outcome,
    deregister_call,
    is_call_active,
    register_call,
    wait_for_call_inactive,
)
from framework.database.connection import get_async_session, get_database
from framework.services.execution_contract import TERMINAL_OUTCOME_INCOMPLETE, TERMINAL_OUTCOME_USER_STOPPED
from framework.utils import redis_pool
from tests.integration.conftest import CompletionIntent
from tests.integration.test_background_completion_coalescing import make_runnable
from tests.integration.test_root_background_cancellation import background_child, live_call, statuses

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.sub_agents]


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
    original = config_settings.REDIS_URL
    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://127.0.0.1:1/0")
    redis_pool.reset_shared_redis()
    try:
        yield
    finally:
        monkeypatch.setattr(config_settings, "REDIS_URL", original)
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

    await (await get_database()).delete_agent(state.agent_id)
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
        env={**os.environ, "REDIS_URL": config_settings.REDIS_URL or ""},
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
