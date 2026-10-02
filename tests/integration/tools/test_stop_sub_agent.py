"""``stop_sub_agent`` through ``Tool.run`` against real background children.

Covers the delivered stop (confirmed through the job row), the queued and
already-finished cases, the UI run-stop fallback for a call that is claimed but
not registered, and the one outcome that must never read as success: a stop
that could not be delivered at all.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
import os
from typing import Any

import pytest
import pytest_asyncio

from config import settings as config_settings
from framework.batch.background_follow_up import background_follow_up_seed_part_id
from framework.cancellation import _cancel_key
from framework.utils.redis_pool import close_shared_redis, get_shared_redis
from tests.integration.tools.background_children import (
    SETTLE_TIMEOUT_SECONDS,
    BackgroundChildren,
    ProviderCall,
    ToolUse,
    background_children,
)

pytestmark = [pytest.mark.integration, pytest.mark.sub_agents]

_STOPPED = "Sub-agent stopped. No completion follow-up will arrive."
# The suite keeps tests off Redis; the run-stop marker case opts in to the test Redis.
_TEST_REDIS_URL = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


def _held_script(gate: asyncio.Event) -> Callable[[ProviderCall], Any]:
    async def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            if "START" in call.last_user_text() and not call.last_tool_results():
                return [
                    ToolUse("ResearchAgent", {"message": "Long research A.", "blocking": False}),
                    ToolUse("ResearchAgent", {"message": "Quick research B.", "blocking": False}),
                ]
            return ["noted"]
        if "Quick research B." in call.last_user_text() or call.follows_own_reply or call.last_tool_results():
            return ["finished"]
        await asyncio.wait_for(gate.wait(), SETTLE_TIMEOUT_SECONDS)
        return ["finished"]

    return script


async def _claimed_unregistered(harness: BackgroundChildren) -> str:
    """A job a worker claimed whose run never registered its cancellable call."""
    task_id = await harness.queue_deferred_child()
    await harness.execute(
        """
        UPDATE batch_jobs
        SET status = 'processing', started_at = now(), claim_token = gen_random_uuid(),
            claim_generation = claim_generation + 1, claim_started_at = now(), claim_owner_id = 'orch-test-worker',
            lease_expires_at = now() + INTERVAL '900 seconds', heartbeat_at = now()
        WHERE id = :id AND status = 'queued'
        """,
        {"id": task_id},
    )
    return task_id


async def test_stop_confirms_running_and_queued_tasks_and_is_idempotent(children) -> None:
    """Fails when a delivered stop is unconfirmed, a finished task reads as stoppable, or a foreign caller can
    stop the task."""
    gate = asyncio.Event()
    harness: BackgroundChildren = await children(_held_script(gate))
    await harness.root_turn("START")
    long_id, quick_id = await harness.background_task_ids("ResearchAgent")
    await harness.wait_for_status(long_id, {"processing"})
    await harness.wait_for_status(quick_id, {"completed"})

    other_conversation = await harness.new_conversation()
    for caller, runtime in {
        "other user": harness.runtime(user_id="afp:v1:other-user"),
        "other agent": harness.runtime(agent="ResearchAgent"),
        "other conversation": harness.runtime(conversation_id=other_conversation),
    }.items():
        error = (await harness.run_tool("stop_sub_agent", {"task_id": long_id}, runtime)).failed("TASK_NOT_FOUND")
        assert error["error_info"]["details"]["available_tasks"] == [], caller
    assert (await harness.job(long_id))["status"] == "processing"
    (await harness.run_tool("stop_sub_agent", {"task_id": long_id}, harness.runtime(conversation_id=None))).failed(
        "MISSING_CONTEXT"
    )

    stopped = (await harness.run_tool("stop_sub_agent", {"task_id": long_id}, harness.runtime())).ok()
    assert stopped == {
        "task_id": long_id,
        "stopped": True,
        "status": "cancelled",
        "confirmed": True,
        "note": _STOPPED,
    }
    assert (await harness.job(long_id))["status"] == "cancelled"
    again = (await harness.run_tool("stop_sub_agent", {"task_id": long_id}, harness.runtime())).ok()
    assert again == {
        "task_id": long_id,
        "stopped": False,
        "status": "cancelled",
        "note": "Sub-agent had already cancelled; nothing to stop.",
    }
    finished = (await harness.run_tool("stop_sub_agent", {"task_id": quick_id}, harness.runtime())).ok()
    assert finished == {
        "task_id": quick_id,
        "stopped": False,
        "status": "completed",
        "note": "Sub-agent had already completed; nothing to stop.",
    }

    queued_id = await harness.queue_deferred_child()
    queued = (await harness.run_tool("stop_sub_agent", {"task_id": queued_id}, harness.runtime())).ok()
    assert queued == {
        "task_id": queued_id,
        "stopped": True,
        "status": "cancelled",
        "confirmed": True,
        "note": "Queued sub-agent cancelled before it started.",
    }

    await asyncio.sleep(2)
    seeds = {part.id for part in await harness.parts()}
    assert background_follow_up_seed_part_id(long_id) not in seeds
    assert background_follow_up_seed_part_id(quick_id) in seeds
    harness.assert_clean()


async def test_an_unregistered_call_is_stopped_through_the_run_stop_fallback(children) -> None:
    """Fails when a claimed-but-unregistered call reads as 'running, nothing stopped' instead of being stopped
    by the owner-scoped marker and the job row, as the UI run-stop path does."""
    harness: BackgroundChildren = await children(_held_script(asyncio.Event()))
    task_id = await _claimed_unregistered(harness)
    call_id = task_id.removeprefix("sub_agent_")

    with pytest.MonkeyPatch.context() as redis_opt_in:
        redis_opt_in.setattr(config_settings, "REDIS_URL", _TEST_REDIS_URL)
        await close_shared_redis()
        try:
            stopped = (await harness.run_tool("stop_sub_agent", {"task_id": task_id}, harness.runtime())).ok()
            redis = await get_shared_redis()
            assert redis is not None
            marker = await redis.get(_cancel_key(call_id))
            await redis.delete(_cancel_key(call_id))
        finally:
            await close_shared_redis()
    assert stopped == {
        "task_id": task_id,
        "stopped": True,
        "status": "cancelled",
        "confirmed": True,
        "note": _STOPPED,
    }
    assert marker is not None
    assert json.loads(marker)["user_id"] == harness.user_id
    harness.assert_clean()


async def test_an_undeliverable_stop_is_an_error_not_a_success(children) -> None:
    """Fails when a stop that neither the stop marker nor the job row accepted returns a success shape.

    Redis is unavailable here (the suite default), so the owner-scoped marker cannot be left; the job row alone
    stops the first task, and a trigger that keeps the second row running leaves nothing that could stop it.
    """
    harness: BackgroundChildren = await children(_held_script(asyncio.Event()))
    reachable_id = await _claimed_unregistered(harness)
    blocked_id = await _claimed_unregistered(harness)

    via_row = (await harness.run_tool("stop_sub_agent", {"task_id": reachable_id}, harness.runtime())).ok()
    assert via_row == {
        "task_id": reachable_id,
        "stopped": True,
        "status": "cancelled",
        "confirmed": True,
        "note": _STOPPED,
    }

    await harness.execute(
        "CREATE FUNCTION orch_keep_running() RETURNS trigger AS $$ BEGIN RETURN NULL; END $$ LANGUAGE plpgsql"
    )
    await harness.execute(
        "CREATE TRIGGER orch_keep_running BEFORE UPDATE ON batch_jobs FOR EACH ROW "
        "WHEN (NEW.status = 'cancelled') EXECUTE FUNCTION orch_keep_running()"
    )
    unavailable = (await harness.run_tool("stop_sub_agent", {"task_id": blocked_id}, harness.runtime())).failed(
        "CANCELLATION_UNAVAILABLE"
    )
    assert unavailable["error_message"] == (
        "The stop could not be delivered; the sub-agent is still running. Tell the user, or call stop_sub_agent "
        "again later in this conversation."
    )
    assert (await harness.job(blocked_id))["status"] == "processing"
    harness.assert_clean()
