"""Unit tests for the per-conversation follow-up serialization mutex.

The follow-up path (``framework/services/root_agent_follow_up_service.py``) runs a
root-agent turn per background completion. Two completions on one conversation
must serialize so they don't reserve seq blocks and rebuild/append root history
concurrently. These tests cover the local-fallback (no-Redis) path, which is the
real cross-task mutex on a single worker, plus the key composition and the
Redis-acquire/release idiom with a mocked async client.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.utils import conversation_serializer
from framework.utils.conversation_serializer import _build_key, serialize_conversation_follow_up

pytestmark = pytest.mark.unit


@pytest.fixture()
def _no_redis(monkeypatch):
    async def _none():
        return None

    monkeypatch.setattr(conversation_serializer, "get_shared_redis", _none)
    yield


def test_build_key_isolates_tenant_and_conversation():
    assert _build_key("tenant-a", "conv-1") == "agentflow_conversation_follow_up_lock:tenant-a:conv-1"


def test_build_key_missing_tenant_uses_placeholder():
    assert _build_key(None, "conv-1") == "agentflow_conversation_follow_up_lock:dev:conv-1"


@pytest.mark.asyncio
async def test_same_conversation_serializes(_no_redis):
    """Two concurrent holders on one conversation never overlap."""
    active = 0
    max_active = 0
    order: list[str] = []

    async def _body(tag: str) -> None:
        nonlocal active, max_active
        async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
            active += 1
            max_active = max(max_active, active)
            order.append(f"enter-{tag}")
            await asyncio.sleep(0.02)
            order.append(f"exit-{tag}")
            active -= 1

    await asyncio.gather(_body("a"), _body("b"))

    assert max_active == 1
    # Whichever entered first fully completes before the other enters.
    assert order in (
        ["enter-a", "exit-a", "enter-b", "exit-b"],
        ["enter-b", "exit-b", "enter-a", "exit-a"],
    )


@pytest.mark.asyncio
async def test_different_conversations_run_in_parallel(_no_redis):
    """Distinct conversations are not blocked by each other."""
    active = 0
    max_active = 0
    started = asyncio.Event()

    async def _body(conversation_id: str) -> None:
        nonlocal active, max_active
        async with serialize_conversation_follow_up(tenant_id="t", conversation_id=conversation_id):
            active += 1
            max_active = max(max_active, active)
            if active >= 2:
                started.set()
            await asyncio.wait_for(started.wait(), timeout=1.0)
            active -= 1

    await asyncio.gather(_body("conv-1"), _body("conv-2"))

    assert max_active == 2


@pytest.mark.asyncio
async def test_blank_conversation_id_is_passthrough(_no_redis):
    """A missing conversation id can't be keyed; the body still runs."""
    ran = False
    async with serialize_conversation_follow_up(tenant_id="t", conversation_id=""):
        ran = True
    assert ran is True


@pytest.mark.asyncio
async def test_redis_acquire_and_compare_and_delete_release():
    """When Redis is available, acquire uses SET NX PX and release is a
    compare-and-delete keyed on the caller's own owner token."""
    redis_client = MagicMock()
    redis_client.set = AsyncMock(return_value=True)
    redis_client.eval = AsyncMock(return_value=1)

    async def _redis():
        return redis_client

    with patch.object(conversation_serializer, "get_shared_redis", _redis):
        async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
            pass

    set_kwargs = redis_client.set.await_args.kwargs
    assert redis_client.set.await_args.args[0] == "agentflow_conversation_follow_up_lock:t:conv-1"
    assert set_kwargs["nx"] is True
    assert set_kwargs["px"] > 0
    owner_token = redis_client.set.await_args.args[1]

    redis_client.eval.assert_awaited_once()
    eval_args = redis_client.eval.await_args.args
    assert eval_args[2] == "agentflow_conversation_follow_up_lock:t:conv-1"
    assert eval_args[3] == owner_token


@pytest.mark.asyncio
async def test_redis_acquire_error_falls_back_to_local_lock():
    """A Redis acquire error must not block the follow-up — it degrades to the
    per-process lock so the body still runs and serializes locally."""
    redis_client = MagicMock()
    redis_client.set = AsyncMock(side_effect=RuntimeError("redis down"))

    async def _redis():
        return redis_client

    ran = False
    with patch.object(conversation_serializer, "get_shared_redis", _redis):
        async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
            ran = True

    assert ran is True
    # No spurious compare-and-delete against a key we never acquired.
    assert not hasattr(redis_client.eval, "assert_awaited") or redis_client.eval.await_count == 0


def test_held_lock_ttl_exceeds_background_job_ceiling():
    """REGRESSION (finding D): the held-lock TTL must be >= the job/turn ceiling.

    A /chat or follow-up holder running longer than the TTL would lose its key
    mid-turn and a queued follow-up would proceed concurrently — the exact race
    this mutex prevents. The old 300s TTL was below the 900s job ceiling.
    """
    from framework.batch.processor import BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS

    assert conversation_serializer._DEFAULT_TTL_SECONDS >= BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS
    # A contended waiter must also wait at least as long as a holder can hold,
    # or it would give up and proceed unserialized before the holder finishes.
    assert conversation_serializer._DEFAULT_WAIT_SECONDS >= BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_redis_acquire_sets_ttl_covering_job_ceiling():
    """The Redis SET NX PX TTL written on acquire covers the job/turn ceiling so a
    long-running holder's key does not expire mid-turn."""
    from framework.batch.processor import BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS

    redis_client = MagicMock()
    redis_client.set = AsyncMock(return_value=True)
    redis_client.eval = AsyncMock(return_value=1)

    async def _redis():
        return redis_client

    with patch.object(conversation_serializer, "get_shared_redis", _redis):
        async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
            pass

    px_ms = redis_client.set.await_args.kwargs["px"]
    assert px_ms >= int(BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS * 1000)


@pytest.mark.asyncio
async def test_redis_release_runs_even_when_body_raises():
    redis_client = MagicMock()
    redis_client.set = AsyncMock(return_value=True)
    redis_client.eval = AsyncMock(return_value=1)

    async def _redis():
        return redis_client

    with patch.object(conversation_serializer, "get_shared_redis", _redis):  # noqa: SIM117 — distinct context purpose
        with pytest.raises(ValueError, match="boom"):
            async with serialize_conversation_follow_up(tenant_id="t", conversation_id="conv-1"):
                raise ValueError("boom")

    redis_client.eval.assert_awaited_once()
