"""Unit tests for request-level idempotency / dedup.

Protects ``chat_with_agent`` from duplicate LLM calls triggered by client
retries. The dedup lock is short-lived (30s) and keyed on
``(tenant, conversation_id, message_id)``. Tests cover:

- Redis-backed acquire/release with mocked async client
- Local fallback when Redis is unavailable
- Fallback activation on Redis errors mid-request
- TTL expiry allowing legitimate retries after the window
- Release-on-success freeing the slot for quick follow-ups
- Missing IDs short-circuit to ``True`` (no dedup)
- Metric emission for every acquire outcome + backend combination
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.utils import request_dedup
from framework.utils.request_dedup import (
    _build_key,
    _local_acquire,
    _local_mirror,
    _local_release,
    _reset_for_testing,
    release_request_lock,
    try_acquire_request_lock,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_dedup_state():
    _reset_for_testing()
    yield
    _reset_for_testing()


@pytest.fixture()
def _mock_metrics_client():
    client = MagicMock()
    with patch("framework.observability.metrics.MetricsClient.get", return_value=client):
        yield client


@pytest.fixture()
def _no_redis(monkeypatch):
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", None, raising=False)
    yield


@pytest.fixture()
def _force_redis_none(monkeypatch):
    """Force ``_get_redis`` to resolve to None without touching config."""

    async def _none():
        return None

    monkeypatch.setattr(request_dedup, "_get_redis", _none)
    yield


# ---------------------------------------------------------------------------
# Key composition
# ---------------------------------------------------------------------------


def test_build_key_format():
    assert _build_key("tenant-a", "conv-1", "msg-1") == "agentflow_request_lock:tenant-a:conv-1:msg-1"


def test_build_key_missing_tenant_uses_placeholder():
    assert _build_key(None, "conv-1", "msg-1") == "agentflow_request_lock:_:conv-1:msg-1"
    assert _build_key("", "conv-1", "msg-1") == "agentflow_request_lock:_:conv-1:msg-1"
    assert _build_key("   ", "conv-1", "msg-1") == "agentflow_request_lock:_:conv-1:msg-1"


# ---------------------------------------------------------------------------
# Local fallback primitives
# ---------------------------------------------------------------------------


def test_local_acquire_first_wins():
    assert _local_acquire("k1", 5) is True
    assert _local_acquire("k1", 5) is False  # second attempt blocked


def test_local_acquire_after_expiry():
    assert _local_acquire("k1", 0.05) is True
    time.sleep(0.08)
    assert _local_acquire("k1", 5) is True  # expired, re-acquirable


def test_local_release_allows_reacquire():
    assert _local_acquire("k1", 10) is True
    _local_release("k1")
    assert _local_acquire("k1", 10) is True


def test_local_release_noop_for_missing_key():
    # Must not raise.
    _local_release("never-seen")


def test_reacquiring_expired_key_moves_to_tail():
    """Re-acquiring an expired key that the front-only cleanup couldn't
    reach must move the entry to the tail of the OrderedDict, not update
    in place. Otherwise the "ordered by expiry" invariant breaks and
    genuinely-expired entries behind it accumulate forever.
    """
    # k1 expires in 5s (far-future, blocks front cleanup)
    assert _local_acquire("k1", 5) is True
    # k2 expires in 0.05s (soon)
    assert _local_acquire("k2", 0.05) is True
    # k3 expires in 5s (far-future)
    assert _local_acquire("k3", 5) is True

    # Order after initial inserts: k1, k2, k3
    assert list(request_dedup._local_locks.keys()) == ["k1", "k2", "k3"]

    # Let k2 expire.
    time.sleep(0.08)

    # Re-acquiring k2 should work (it's expired) AND it should move to
    # the tail of the OrderedDict so the ordering invariant holds.
    assert _local_acquire("k2", 5) is True

    # k2 must now be at the tail, not in its old middle position.
    assert list(request_dedup._local_locks.keys()) == ["k1", "k3", "k2"]


def test_local_mirror_unconditionally_sets_entry():
    """``_local_mirror`` must overwrite any existing state — used by the
    Redis acquire path where Redis is authoritative. Unlike
    ``_local_acquire`` it never rejects on existing state.
    """
    # Prime a fresh local lock.
    assert _local_acquire("k1", 10) is True
    assert "k1" in request_dedup._local_locks
    first_expiry = request_dedup._local_locks["k1"][0]

    # Mirror with a different TTL — must overwrite the existing entry
    # and move it to the tail.
    time.sleep(0.02)
    _local_mirror("k1", 20)
    second_expiry = request_dedup._local_locks["k1"][0]
    assert second_expiry > first_expiry


# ---------------------------------------------------------------------------
# try_acquire_request_lock — local fallback path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_try_acquire_local_first_request_wins(_force_redis_none, _mock_metrics_client):
    acquired = await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    assert acquired is True

    last_call = _mock_metrics_client.increment.call_args
    assert last_call.args[0] == "request_dedup"
    tags = last_call.kwargs["tags"]
    assert "outcome:acquired" in tags
    assert "backend:local" in tags


@pytest.mark.asyncio
async def test_try_acquire_local_duplicate_fails(_force_redis_none, _mock_metrics_client):
    await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    acquired = await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    assert acquired is False

    # Metric tagged outcome:duplicate
    duplicate_calls = [
        call
        for call in _mock_metrics_client.increment.call_args_list
        if call.args[0] == "request_dedup" and "outcome:duplicate" in call.kwargs["tags"]
    ]
    assert len(duplicate_calls) == 1


@pytest.mark.asyncio
async def test_try_acquire_different_conversations_both_succeed(_force_redis_none):
    acquired_a = await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    acquired_b = await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-2",
        message_id="msg-1",
    )
    acquired_c = await try_acquire_request_lock(
        tenant_id="tenant-b",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    assert acquired_a is True
    assert acquired_b is True  # Different conv, different key
    assert acquired_c is True  # Different tenant, different key


@pytest.mark.asyncio
async def test_try_acquire_missing_ids_allow_request(_force_redis_none):
    """Missing conversation_id or message_id short-circuits to True so
    downstream validation surfaces the real error.
    """
    assert await try_acquire_request_lock(tenant_id="tenant-a", conversation_id="", message_id="msg-1") is True
    assert await try_acquire_request_lock(tenant_id="tenant-a", conversation_id="conv-1", message_id="") is True


@pytest.mark.asyncio
async def test_release_after_acquire_allows_reacquire(_force_redis_none):
    await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    await release_request_lock("tenant-a", "conv-1", "msg-1")
    # Fast-follow retry now succeeds.
    assert (
        await try_acquire_request_lock(
            tenant_id="tenant-a",
            conversation_id="conv-1",
            message_id="msg-1",
        )
        is True
    )


@pytest.mark.asyncio
async def test_ttl_expiry_allows_reacquire(_force_redis_none):
    await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
        ttl_sec=0.05,
    )
    # Before expiry, duplicate fails.
    assert (
        await try_acquire_request_lock(
            tenant_id="tenant-a",
            conversation_id="conv-1",
            message_id="msg-1",
            ttl_sec=0.05,
        )
        is False
    )
    await asyncio.sleep(0.08)
    # After expiry, acquire succeeds.
    assert (
        await try_acquire_request_lock(
            tenant_id="tenant-a",
            conversation_id="conv-1",
            message_id="msg-1",
            ttl_sec=5,
        )
        is True
    )


# ---------------------------------------------------------------------------
# try_acquire_request_lock — Redis path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_try_acquire_redis_first_wins(monkeypatch, _mock_metrics_client):
    mock_redis = AsyncMock()
    mock_redis.set.return_value = True  # SETNX succeeded

    async def _fake_get_redis():
        return mock_redis

    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    acquired = await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    assert acquired is True

    mock_redis.set.assert_awaited_once()
    call_kwargs = mock_redis.set.call_args.kwargs
    assert call_kwargs.get("nx") is True
    # PX (milliseconds) so sub-second TTLs don't truncate to zero.
    assert call_kwargs.get("px") == 30_000

    tags = _mock_metrics_client.increment.call_args.kwargs["tags"]
    assert "outcome:acquired" in tags
    assert "backend:redis" in tags


@pytest.mark.asyncio
async def test_redis_acquire_uses_px_for_subsecond_ttls(monkeypatch, _mock_metrics_client):
    """Regression for the Bugbot finding: ``ttl_sec`` is typed as float
    but the old code passed ``ex=int(ttl_sec)`` to Redis, which silently
    truncated sub-second values to 0 and tripped
    ``ERR invalid expire time``. Switching to ``px`` (millisecond
    expiry) preserves float precision.
    """
    mock_redis = AsyncMock()
    mock_redis.set.return_value = True

    async def _fake_get_redis():
        return mock_redis

    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    acquired = await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
        ttl_sec=0.5,
    )
    assert acquired is True

    call_kwargs = mock_redis.set.call_args.kwargs
    # Must NOT pass ``ex`` (integer seconds) — that would truncate 0.5 to 0.
    assert "ex" not in call_kwargs
    # Must pass ``px`` (milliseconds) with the original precision preserved.
    assert call_kwargs.get("px") == 500


@pytest.mark.asyncio
async def test_redis_acquire_clamps_zero_ttl_to_minimum(monkeypatch, _mock_metrics_client):
    """Even for a zero TTL, Redis must get a valid ``px`` (>= 1ms) so
    it doesn't reject the command with "ERR invalid expire time".
    """
    mock_redis = AsyncMock()
    mock_redis.set.return_value = True

    async def _fake_get_redis():
        return mock_redis

    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
        ttl_sec=0.0,
    )
    call_kwargs = mock_redis.set.call_args.kwargs
    assert call_kwargs.get("px") == 1  # clamped minimum


@pytest.mark.asyncio
async def test_redis_acquire_mirrors_to_local_for_outage_protection(monkeypatch, _mock_metrics_client):
    """Regression for the Bugbot finding: a successful Redis acquire must
    mirror into the local map so that a subsequent retry which arrives
    *during* a mid-request Redis outage still sees the in-flight state
    and rejects the duplicate. Without the mirror, the retry's Redis
    SET raises → fall-through to ``_local_acquire`` → empty map →
    returns True → duplicate LLM call is allowed.
    """
    # First call: Redis is healthy, SET NX succeeds.
    mock_redis = AsyncMock()
    mock_redis.set.return_value = True

    async def _fake_get_redis_healthy():
        return mock_redis

    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis_healthy)

    first = await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    assert first is True

    # Local map must have been populated via the mirror.
    assert _build_key("tenant-a", "conv-1", "msg-1") in request_dedup._local_locks

    # Second call: Redis is now down, SET raises.
    mock_redis.set.side_effect = ConnectionError("redis went down mid-request")
    second = await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    # Local fallback sees the mirrored entry → rejects the duplicate.
    assert second is False


@pytest.mark.asyncio
async def test_try_acquire_redis_duplicate_returns_false(monkeypatch, _mock_metrics_client):
    mock_redis = AsyncMock()
    mock_redis.set.return_value = None  # SETNX failed — key exists

    async def _fake_get_redis():
        return mock_redis

    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    acquired = await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    assert acquired is False

    tags = _mock_metrics_client.increment.call_args.kwargs["tags"]
    assert "outcome:duplicate" in tags
    assert "backend:redis" in tags


@pytest.mark.asyncio
async def test_try_acquire_redis_error_falls_through_to_local(monkeypatch, _mock_metrics_client):
    mock_redis = AsyncMock()
    mock_redis.set.side_effect = ConnectionError("redis down")

    async def _fake_get_redis():
        return mock_redis

    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    acquired = await try_acquire_request_lock(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    assert acquired is True  # Local fallback succeeded

    # Metric should show the local-backend acquire.
    tags = _mock_metrics_client.increment.call_args.kwargs["tags"]
    assert "outcome:acquired" in tags
    assert "backend:local" in tags


@pytest.mark.asyncio
async def test_release_redis_compare_and_deletes_with_owner_token(monkeypatch):
    """Release of an owned lock must use a Lua compare-and-delete keyed on
    this request's owner token — never an unconditional ``delete`` — so a
    request can only ever drop its OWN lock.
    """
    mock_redis = AsyncMock()
    mock_redis.set.return_value = True

    async def _fake_get_redis():
        return mock_redis

    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    await try_acquire_request_lock(tenant_id="tenant-a", conversation_id="conv-1", message_id="msg-1")
    key = "agentflow_request_lock:tenant-a:conv-1:msg-1"
    owner_token = request_dedup._current_lock_token(key)
    assert owner_token is not None

    await release_request_lock("tenant-a", "conv-1", "msg-1")

    # No unconditional delete — the compare-and-delete Lua script runs
    # with the key and this request's owner token.
    mock_redis.delete.assert_not_awaited()
    mock_redis.eval.assert_awaited_once()
    eval_args = mock_redis.eval.call_args.args
    assert "redis.call('get', KEYS[1]) == ARGV[1]" in eval_args[0]
    assert eval_args[1] == 1
    assert eval_args[2] == key
    assert eval_args[3] == owner_token


@pytest.mark.asyncio
async def test_release_without_owned_token_does_not_touch_redis(monkeypatch):
    """A release with no recorded owner token (this context never acquired
    the lock) must NOT issue any Redis mutation — that is exactly the path
    that would otherwise clobber a different in-flight request's lock.
    """
    mock_redis = AsyncMock()

    async def _fake_get_redis():
        return mock_redis

    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    await release_request_lock("tenant-a", "conv-1", "msg-1")

    mock_redis.eval.assert_not_awaited()
    mock_redis.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_release_redis_error_does_not_raise(monkeypatch):
    mock_redis = AsyncMock()
    mock_redis.set.return_value = True
    mock_redis.eval.side_effect = ConnectionError("redis down")

    async def _fake_get_redis():
        return mock_redis

    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    await try_acquire_request_lock(tenant_id="tenant-a", conversation_id="conv-1", message_id="msg-1")
    # Must not raise even when the compare-and-delete Lua call errors.
    await release_request_lock("tenant-a", "conv-1", "msg-1")


# ---------------------------------------------------------------------------
# Owner-token fencing — a release must only ever drop its OWN lock
# ---------------------------------------------------------------------------


class _FakeRedis:
    """Minimal in-memory Redis honouring the exact subset the dedup helper
    uses: ``SET NX PX``, ``GET``, ``DELETE`` and the compare-and-delete
    ``EVAL`` Lua script. Faithful enough that an unconditional release
    (es/main) genuinely clobbers a foreign lock while the fenced release
    (this branch) does not.
    """

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    async def set(self, key, value, px=None, nx=False):  # noqa: ARG002 — px unused: no TTL expiry in-test
        if nx and key in self._store:
            return None
        self._store[key] = value
        return True

    async def delete(self, key):
        return 1 if self._store.pop(key, None) is not None else 0

    async def eval(self, script, numkeys, *args):  # noqa: ARG002 — numkeys fixed at 1 by caller
        key = args[0]
        token = args[1]
        # Mirrors: if get(KEYS[1]) == ARGV[1] then del(KEYS[1]) else 0
        if "redis.call('get', KEYS[1]) == ARGV[1]" not in script:
            raise AssertionError(f"unexpected release script: {script!r}")
        if self._store.get(key) == token:
            self._store.pop(key, None)
            return 1
        return 0


@pytest.mark.asyncio
async def test_explicit_owner_token_releases_redis_lock_when_context_is_lost(monkeypatch):
    """A captured owner token must release the lock even if cleanup runs in
    a different task/context from acquisition.
    """
    fake = _FakeRedis()

    async def _fake_get_redis():
        return fake

    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    assert await try_acquire_request_lock(tenant_id="tenant-a", conversation_id="conv-1", message_id="msg-1") is True
    key = _build_key("tenant-a", "conv-1", "msg-1")
    owner_token = request_dedup.get_request_lock_owner_token(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    assert owner_token == fake._store[key]

    request_dedup._current_lock_tokens.set({})

    await release_request_lock("tenant-a", "conv-1", "msg-1", owner_token=owner_token)

    assert key not in fake._store
    assert key not in request_dedup._local_locks


@pytest.mark.asyncio
async def test_explicit_owner_token_releases_local_lock_when_context_is_lost(_force_redis_none):
    assert await try_acquire_request_lock(tenant_id="tenant-a", conversation_id="conv-1", message_id="msg-1") is True
    key = _build_key("tenant-a", "conv-1", "msg-1")
    owner_token = request_dedup.get_request_lock_owner_token(
        tenant_id="tenant-a",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    assert owner_token == request_dedup._local_locks[key][1]

    request_dedup._current_lock_tokens.set({})

    await release_request_lock("tenant-a", "conv-1", "msg-1", owner_token=owner_token)

    assert key not in request_dedup._local_locks


@pytest.mark.asyncio
async def test_foreign_release_cannot_clobber_other_requests_redis_lock(monkeypatch):
    """Lost-mutual-exclusion regression (Redis path).

    Request A acquires the dedup lock and is still in-flight. A *late /
    retried* release for the same key — issued from a different request
    (its own task/context) that does NOT own A's lock — must NOT delete
    A's still-held lock. Each request runs as its own asyncio task, so
    each has an isolated owner-token ContextVar exactly like production.

    With es/main's unconditional ``redis_client.delete(key)`` the foreign
    releaser wipes A's lock and a third request sails through and
    double-processes. The owner-token compare-and-delete prevents that.
    """
    fake = _FakeRedis()

    async def _fake_get_redis():
        return fake

    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    key = _build_key("tenant-a", "conv-1", "msg-1")
    a_holding = asyncio.Event()
    a_may_release = asyncio.Event()

    async def _request_a():
        """Acquires, holds the lock across B's lifetime, then releases."""
        assert (
            await try_acquire_request_lock(tenant_id="tenant-a", conversation_id="conv-1", message_id="msg-1") is True
        )
        a_holding.set()
        await a_may_release.wait()
        await release_request_lock("tenant-a", "conv-1", "msg-1")

    async def _request_b_duplicate():
        """Loses the SET NX race, then runs its own finally-block release.
        B never owned the lock — its release must be a no-op on A's lock.
        """
        assert (
            await try_acquire_request_lock(tenant_id="tenant-a", conversation_id="conv-1", message_id="msg-1") is False
        )
        await release_request_lock("tenant-a", "conv-1", "msg-1")

    a_task = asyncio.create_task(_request_a())
    await a_holding.wait()
    assert key in fake._store  # A's lock is live
    a_token = fake._store[key]

    # B runs fully (acquire-fail + release) while A still holds the lock.
    await asyncio.create_task(_request_b_duplicate())

    # THE ASSERTION THAT FAILS ON es/main: B's release must NOT have
    # deleted A's still-held lock.
    assert key in fake._store, "foreign releaser clobbered another request's in-flight lock"
    assert fake._store[key] == a_token  # untouched, still A's token

    # A third request still correctly sees the in-flight lock → rejected.
    assert await try_acquire_request_lock(tenant_id="tenant-a", conversation_id="conv-1", message_id="msg-1") is False

    # A's own release DOES drop the lock (true owner can release).
    a_may_release.set()
    await a_task
    assert key not in fake._store  # true owner released successfully


@pytest.mark.asyncio
async def test_foreign_release_cannot_clobber_other_requests_local_lock(_force_redis_none):
    """Lost-mutual-exclusion regression (in-memory fallback path).

    Same scenario with Redis unavailable, exercising the local fallback's
    owner-checked delete. A foreign releaser (no matching owner token in
    its task/context) must not pop another request's live local lock; the
    true owner's release must.
    """
    key = _build_key("tenant-a", "conv-1", "msg-1")
    a_holding = asyncio.Event()
    a_may_release = asyncio.Event()

    async def _request_a():
        assert (
            await try_acquire_request_lock(tenant_id="tenant-a", conversation_id="conv-1", message_id="msg-1") is True
        )
        a_holding.set()
        await a_may_release.wait()
        await release_request_lock("tenant-a", "conv-1", "msg-1")

    async def _request_b_foreign_release():
        # B never acquired this key → no owner token in its context, so
        # its release must be a no-op against A's live lock.
        await release_request_lock("tenant-a", "conv-1", "msg-1")

    a_task = asyncio.create_task(_request_a())
    await a_holding.wait()
    assert key in request_dedup._local_locks
    a_entry = request_dedup._local_locks[key]

    await asyncio.create_task(_request_b_foreign_release())

    assert key in request_dedup._local_locks, "foreign releaser popped another request's local lock"
    assert request_dedup._local_locks[key] == a_entry  # unchanged

    # A's own release (its task owns the token) DOES drop it.
    a_may_release.set()
    await a_task
    assert key not in request_dedup._local_locks
