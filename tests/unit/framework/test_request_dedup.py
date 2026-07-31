"""Unit tests for request-level idempotency / dedup.

Protects ``chat_with_agent`` from duplicate LLM calls triggered by client
retries. The dedup lock is short-lived (30s) and keyed on
``(tenant, conversation_id, message_id)``. Tests cover:

- Redis-backed acquire/release with mocked async client
- Local fallback when Redis is not configured
- Fail-closed behavior when a configured Redis command is ambiguous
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
    RequestLockUnavailable,
    _build_key,
    _local_acquire,
    _local_release,
    release_request_lock,
    try_acquire_request_lock,
)
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = pytest.mark.unit


@pytest.fixture()
def _mock_metrics_client():
    client = MagicMock()
    with patch("framework.observability.metrics.MetricsClient.get", return_value=client):
        yield client


@pytest.fixture()
def _force_redis_none(monkeypatch):
    """Force the explicitly unconfigured local-lock path."""

    async def _none():
        return None

    monkeypatch.setattr(request_dedup.config_settings, "REDIS_URL", None)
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


# ---------------------------------------------------------------------------
# try_acquire_request_lock — explicitly unconfigured local path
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
async def test_configured_redis_error_fails_closed(monkeypatch, _mock_metrics_client):
    mock_redis = AsyncMock()
    mock_redis.set.side_effect = ConnectionError("redis down")

    async def _fake_get_redis():
        return mock_redis

    monkeypatch.setattr(request_dedup.config_settings, "REDIS_URL", "redis://configured")
    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    with pytest.raises(RequestLockUnavailable):
        await try_acquire_request_lock(
            tenant_id="tenant-a",
            conversation_id="conv-1",
            message_id="msg-1",
        )

    assert _build_key("tenant-a", "conv-1", "msg-1") not in request_dedup._local_locks
    _mock_metrics_client.increment.assert_not_called()


@pytest.mark.asyncio
async def test_configured_redis_missing_client_fails_closed(monkeypatch):
    async def _fake_get_redis():
        return None

    monkeypatch.setattr(request_dedup.config_settings, "REDIS_URL", "redis://configured")
    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)

    with pytest.raises(RequestLockUnavailable):
        await try_acquire_request_lock(
            tenant_id="tenant-a",
            conversation_id="conv-1",
            message_id="msg-1",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("command_applied", [False, True])
async def test_ambiguous_redis_acquire_never_falls_back_locally(
    monkeypatch,
    _mock_metrics_client,
    command_applied: bool,
):
    class _AmbiguousRedis:
        def __init__(self):
            self.values = {"request-key": "foreign-owner"} if not command_applied else {}

        async def set(self, key, owner_token, **_kwargs):
            if command_applied:
                self.values[key] = owner_token
            await asyncio.Event().wait()

        async def eval(self, _script, _key_count, key, owner_token):
            if self.values.get(key) == owner_token:
                self.values.pop(key)
                return 1
            return 0

    ambiguous_redis = _AmbiguousRedis()

    async def _fake_get_redis():
        return ambiguous_redis

    monkeypatch.setattr(request_dedup.config_settings, "REDIS_URL", "redis://configured")
    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)
    monkeypatch.setattr(request_dedup, "_REQUEST_LOCK_REDIS_TIMEOUT_SECONDS", 0.001)
    conversation_id = RealTestDataFactory.create_unique_id("conversation")
    message_id = RealTestDataFactory.create_unique_id("message")
    key = _build_key("tenant-a", conversation_id, message_id)
    if not command_applied:
        ambiguous_redis.values = {key: "foreign-owner"}

    with pytest.raises(RequestLockUnavailable):
        await try_acquire_request_lock(
            tenant_id="tenant-a",
            conversation_id=conversation_id,
            message_id=message_id,
        )

    assert key not in request_dedup._local_locks
    assert (key in ambiguous_redis.values) is not command_applied


@pytest.mark.asyncio
async def test_cancelled_redis_acquire_removes_applied_owner_token(monkeypatch, _mock_metrics_client):
    class _CancelledRedis:
        def __init__(self):
            self.values: dict[str, str] = {}
            self.applied = asyncio.Event()

        async def set(self, key, owner_token, **_kwargs):
            self.values[key] = owner_token
            self.applied.set()
            await asyncio.Event().wait()

        async def eval(self, _script, _key_count, key, owner_token):
            if self.values.get(key) == owner_token:
                self.values.pop(key)
                return 1
            return 0

    redis = _CancelledRedis()

    async def _fake_get_redis():
        return redis

    monkeypatch.setattr(request_dedup.config_settings, "REDIS_URL", "redis://configured")
    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)
    key = _build_key("tenant-a", "conv-1", "msg-1")
    acquisition = asyncio.create_task(
        try_acquire_request_lock(
            tenant_id="tenant-a",
            conversation_id="conv-1",
            message_id="msg-1",
        )
    )
    await redis.applied.wait()

    acquisition.cancel()
    with pytest.raises(asyncio.CancelledError):
        await acquisition

    assert key not in redis.values
    assert key not in request_dedup._local_locks
    _mock_metrics_client.increment.assert_not_called()


@pytest.mark.asyncio
async def test_unconfirmed_ambiguous_acquire_advertises_lock_ttl(monkeypatch):
    class _UnconfirmedRedis:
        def __init__(self):
            self.values: dict[str, str] = {}

        async def set(self, key, owner_token, **_kwargs):
            self.values[key] = owner_token
            raise TimeoutError

        async def eval(self, *_args):
            await asyncio.Event().wait()

    redis = _UnconfirmedRedis()

    async def _fake_get_redis():
        return redis

    monkeypatch.setattr(request_dedup.config_settings, "REDIS_URL", "redis://configured")
    monkeypatch.setattr(request_dedup, "_get_redis", _fake_get_redis)
    monkeypatch.setattr(request_dedup, "_REQUEST_LOCK_REDIS_TIMEOUT_SECONDS", 0.001)
    key = _build_key("tenant-a", "conv-1", "msg-1")

    with pytest.raises(RequestLockUnavailable) as exc_info:
        await try_acquire_request_lock(
            tenant_id="tenant-a",
            conversation_id="conv-1",
            message_id="msg-1",
            ttl_sec=37,
        )

    assert redis.values[key]
    assert exc_info.value.retry_after_seconds == 37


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
