"""
Core Cancellation Module Unit Tests

Tests register, cancel, cancel_all, and concurrent access to the
cancellation registry.
"""

import asyncio
import contextlib
import fnmatch
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core import cancellation as cancellation_module
from agentflow_core.cancellation import (
    OperationCancelled,
    active_calls,
    cancel_all_calls,
    cancel_call,
    deregister_call,
    get_active_calls,
    queue_call_cancellation,
    wait_for_call_inactive,
)
from agentflow_core.context.call_registration import register_call
from agentflow_core.execution_contract import (
    TERMINAL_OUTCOME_BLOCKED,
    TERMINAL_OUTCOME_INCOMPLETE,
    TERMINAL_OUTCOME_USER_STOPPED,
)
from agentflow_core.utils import redis_pool
from tests.fixtures.redis_scripts import RegisteredScriptRedis


async def _flush_distributed_cancel_keys():
    """Delete the Redis cancel/active keys this suite registers.

    ``deregister_call`` removes a single call's keys, but tests that cancel
    without deregistering (e.g. test_concurrent_access) leave them behind, and
    ``cancel_all_calls`` scans the distributed registry — so the keys must be
    swept directly between tests.
    """
    try:
        redis = await cancellation_module._get_redis()
    except Exception:  # noqa: BLE001 — no Redis configured: nothing to flush.
        return
    if redis is None:
        return
    for prefix in (
        cancellation_module._DISTRIBUTED_CANCEL_KEY_PREFIX,
        cancellation_module._DISTRIBUTED_ACTIVE_KEY_PREFIX,
    ):
        async for key in redis.scan_iter(f"{prefix}*"):
            await redis.delete(key)


class _FakeRedis(RegisteredScriptRedis):
    def __init__(self):
        self.values: dict[str, str] = {}
        self.scan_returns_bytes = False
        self.raise_on_setex = False
        self.mget_calls: list[list[str]] = []

    async def setex(self, key: str, _ttl: int, value: str) -> None:
        if self.raise_on_setex:
            raise RuntimeError("setex unavailable")
        self.values[key] = value

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def mget(self, keys: list[str]) -> list[str | None]:
        self.mget_calls.append(keys)
        return [self.values.get(key) for key in keys]

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)

    async def eval(self, script, _key_count, key, generation, *_args):
        raw = self.values.get(key)
        if raw is None or json.loads(raw)["generation"] != generation:
            return 0
        if "redis.call('DEL'" in script:
            self.values.pop(key)
        return 1

    def pipeline(self, *, transaction):
        assert transaction is False
        redis = self

        class Pipeline(RegisteredScriptRedis):
            def __init__(self):
                self.commands = []

            def eval(self, *args):
                self.commands.append(args)
                return self

            async def execute(self):
                return [await redis.eval(*args) for args in self.commands]

        return Pipeline()

    async def scan_iter(self, pattern: str):
        for key in list(self.values):
            if fnmatch.fnmatch(key, pattern):
                yield key.encode("utf-8") if self.scan_returns_bytes else key


class TestCancellationCore:
    """Unit tests for core cancellation functionality."""

    @pytest.mark.parametrize(
        ("explicit", "expected"),
        [
            ({}, ("bound", "owner")),
            ({"tenant": "tenant-a"}, ("tenant-a", "owner")),
            ({"user_id": "caller"}, ("bound", "caller")),
            ({"tenant": "tenant-a", "user_id": "caller"}, ("tenant-a", "caller")),
        ],
    )
    async def test_registration_fills_only_missing_owner_fields(self, monkeypatch, explicit, expected):
        monkeypatch.setattr("agentflow_core.context.call_registration.get_tenant_context", lambda: ("bound", "owner"))
        await register_call("context-owner", **explicit)
        try:
            call = active_calls.calls["context-owner"]
            assert (call.tenant, call.user_id) == expected
        finally:
            await deregister_call("context-owner")

    @pytest.mark.asyncio
    async def test_queued_cancellation_reports_delivery_failure(self, monkeypatch):
        redis = _FakeRedis()
        redis.raise_on_setex = True

        async def get_redis():
            return redis

        monkeypatch.setattr(redis_pool, "get_shared_redis", get_redis)
        assert await queue_call_cancellation("queued-outage", tenant="tenant", user_id="owner") is False
        assert redis.values == {}

    @pytest.fixture(autouse=True)
    async def _isolate_registry(self):
        # ``cancel_all_calls``/``get_active_calls`` also scan the distributed
        # (Redis) registry, so clearing only the local ``active_calls.calls`` dict
        # leaks cancel keys from one test into the next (e.g. concurrent-call-*
        # surviving into test_cancel_all_calls). Flush both before and after.
        await _flush_distributed_cancel_keys()
        active_calls.calls.clear()
        try:
            yield
        finally:
            active_calls.calls.clear()
            poller = cancellation_module.active_calls.poll_task
            if poller is not None:
                poller.cancel()
                try:
                    with contextlib.suppress(asyncio.CancelledError):
                        await poller
                finally:
                    cancellation_module.active_calls.poll_task = None
            await _flush_distributed_cancel_keys()

    @pytest.mark.asyncio
    async def test_register_and_deregister_call(self):
        """Test call registration and deregistration."""
        call_id = "test-call-123"

        token = await register_call(call_id)
        assert isinstance(token, asyncio.Event)
        assert not token.is_set()
        assert call_id in active_calls.calls
        assert call_id in await get_active_calls()

        result = await deregister_call(call_id)
        assert result is True
        assert call_id not in active_calls.calls
        assert await deregister_call("non-existent-call") is False

    @pytest.mark.asyncio
    async def test_register_call_rejects_duplicate_active_id(self):
        """A second active call with the same ID must not replace the first token."""
        call_id = "test-call-duplicate"

        token = await register_call(call_id)

        with pytest.raises(ValueError, match="Call already registered"):
            await register_call(call_id)

        assert active_calls.calls[call_id].token is token

    @pytest.mark.asyncio
    async def test_register_call_keeps_local_state_when_distributed_write_fails(self, monkeypatch):
        redis = _FakeRedis()
        redis.raise_on_setex = True

        async def _get_redis():
            return redis

        monkeypatch.setattr(redis_pool, "get_shared_redis", _get_redis)

        token = await register_call("local-after-redis-blip", tenant="tenant-a", user_id="user-a")

        try:
            assert token.is_set() is False
            assert "local-after-redis-blip" in active_calls.calls
            assert await get_active_calls(tenant="tenant-a", user_id="user-a") == ["local-after-redis-blip"]
        finally:
            await deregister_call("local-after-redis-blip")

    @pytest.mark.asyncio
    async def test_cancel_call(self):
        """Test call cancellation sets the token."""
        call_id = "test-call-789"

        token = await register_call(call_id)
        assert not token.is_set()

        result = await cancel_call(call_id)
        assert result is True
        assert token.is_set()

        assert await cancel_call("non-existent-call") is False

    @pytest.mark.asyncio
    async def test_cancel_all_calls(self):
        """Test cancelling all active calls."""
        call_ids = ["call-1", "call-2", "call-3"]
        tokens = {}

        for call_id in call_ids:
            tokens[call_id] = await register_call(call_id)

        cancelled_calls = await cancel_all_calls()
        assert set(cancelled_calls) == set(call_ids)

        for call_id in call_ids:
            assert tokens[call_id].is_set()

        # Deregister (not a local-only ``active_calls.calls.clear()``) so the
        # distributed active-call keys are removed too — otherwise
        # ``cancel_all_calls`` re-discovers them via its Redis scan.
        for call_id in call_ids:
            await deregister_call(call_id)
        assert await cancel_all_calls() == []

    @pytest.mark.asyncio
    async def test_distributed_active_calls_are_visible_and_cancellable(self, monkeypatch):
        redis = _FakeRedis()

        async def _get_redis():
            return redis

        monkeypatch.setattr(redis_pool, "get_shared_redis", _get_redis)

        await redis.setex(
            cancellation_module._active_key("remote-call"),
            3600,
            json.dumps({"tenant": "tenant-a", "user_id": "user-a"}),
        )

        assert await get_active_calls(tenant="tenant-a", user_id="user-a") == ["remote-call"]
        assert await get_active_calls(tenant="tenant-b", user_id="user-a") == []
        assert await cancel_call("remote-call", tenant="tenant-b", user_id="user-a") is False

        assert await cancel_call("remote-call", tenant="tenant-a", user_id="user-a") is True
        assert await redis.get(cancellation_module._cancel_key("remote-call")) is not None

    @pytest.mark.asyncio
    async def test_wait_for_call_inactive_keeps_waiting_for_distributed_settlement(self, monkeypatch):
        active_payload = json.dumps({"tenant": "tenant-a", "user_id": "user-a"})
        distributed_reads: list[object] = [RuntimeError("redis unavailable"), active_payload, None]

        class _SettlingRedis(_FakeRedis):
            async def get(self, _key: str):
                result = distributed_reads.pop(0)
                if isinstance(result, Exception):
                    raise result
                return result

        async def _no_wait(_seconds: float):
            return None

        monkeypatch.setattr(redis_pool, "get_shared_redis", AsyncMock(return_value=_SettlingRedis()))
        monkeypatch.setattr(cancellation_module.asyncio, "sleep", _no_wait)

        assert await wait_for_call_inactive("remote-settling", timeout=1.0, poll_interval=0.01) is True
        assert distributed_reads == []

    @pytest.mark.asyncio
    async def test_wait_for_call_inactive_reports_bounded_timeout_while_call_remains_active(self, monkeypatch):
        still_active = _FakeRedis()
        await still_active.setex(cancellation_module._active_key("remote-active"), 3600, json.dumps({"tenant": "t"}))
        monkeypatch.setattr(redis_pool, "get_shared_redis", AsyncMock(return_value=still_active))

        assert await wait_for_call_inactive("remote-active", timeout=0.0, poll_interval=0.01) is False

    @pytest.mark.asyncio
    async def test_distributed_active_scan_accepts_byte_keys(self, monkeypatch):
        redis = _FakeRedis()
        redis.scan_returns_bytes = True

        async def _get_redis():
            return redis

        monkeypatch.setattr(redis_pool, "get_shared_redis", _get_redis)

        await redis.setex(
            cancellation_module._active_key("remote-bytes"),
            3600,
            json.dumps({"tenant": "tenant-a", "user_id": "user-a"}),
        )

        assert await get_active_calls(tenant="tenant-a", user_id="user-a") == ["remote-bytes"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("call_count", [1, 10, 129])
    async def test_worker_polls_remote_cancellations_in_bounded_batches_after_redis_error(
        self, monkeypatch, call_count
    ):
        class RecoveringRedis(_FakeRedis):
            async def mget(self, keys):
                if not self.mget_calls:
                    self.mget_calls.append(keys)
                    raise RuntimeError("redis blip")
                return await super().mget(keys)

        redis = RecoveringRedis()

        async def get_redis():
            return redis

        async def fast_sleep(_seconds):
            return None

        monkeypatch.setattr(redis_pool, "get_shared_redis", get_redis)
        monkeypatch.setattr(cancellation_module.asyncio, "sleep", fast_sleep)
        tokens = []
        for index in range(call_count):
            call_id = f"remote-{index}"
            token = await register_call(call_id, tenant="tenant-a", user_id="owner")
            tokens.append(token)
            generation = json.loads(redis.values[cancellation_module._active_key(call_id)])["generation"]
            key = cancellation_module._cancel_key(call_id)
            redis.values[key] = json.dumps(
                {
                    "tenant": "tenant-a",
                    "user_id": "owner",
                    "generation": generation,
                    "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
                }
            )

        poll_task = cancellation_module.active_calls.poll_task
        assert poll_task is not None
        await poll_task

        assert all(token.is_set() for token in tokens)
        batch_sizes = [min(call_count, 128)] + ([1] if call_count == 129 else [])
        assert [len(keys) for keys in redis.mget_calls] == [batch_sizes[0], *batch_sizes]

    @pytest.mark.asyncio
    async def test_batched_activity_leases_keep_stopped_producers_and_fail_closed_on_replacement_and_outage(
        self, monkeypatch
    ):
        """One renewal RPC owns multiple calls, including Stop cleanup; delayed replies cannot extend authority."""
        clock = SimpleNamespace(now=100.0)
        attempts = []

        class LeaseRedis(_FakeRedis):
            def pipeline(self, *, transaction):
                pipeline = super().pipeline(transaction=transaction)
                execute = pipeline.execute

                async def execute_with_faults():
                    attempts.append((clock.now, [command[2] for command in pipeline.commands]))
                    if len(attempts) >= 3:
                        raise ConnectionError("renewal unavailable")
                    if len(attempts) == 2:
                        key = cancellation_module._active_key("lease-replaced")
                        owner = json.loads(self.values[key])
                        owner["generation"] = "replacement"
                        self.values[key] = json.dumps(owner)
                    results = await execute()
                    clock.now += 5  # Dispatch, not completion, starts the renewed lease.
                    return results

                pipeline.execute = execute_with_faults
                return pipeline

        redis = LeaseRedis()

        async def get_redis():
            return redis

        async def advance_poll(_seconds):
            clock.now += 17 if clock.now == 190 else 20

        monkeypatch.setattr(redis_pool, "get_shared_redis", get_redis)
        monkeypatch.setattr(cancellation_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
        monkeypatch.setattr(cancellation_module.asyncio, "sleep", advance_poll)
        ids = ["lease-stopped", "lease-replaced", "lease-outage"]
        tokens = {}
        try:
            for call_id in ids:
                tokens[call_id] = await register_call(
                    call_id, tenant="tenant-a", user_id="owner", require_distributed=True
                )
            assert await cancel_call("lease-stopped", tenant="tenant-a", user_id="owner")
            poller = cancellation_module.active_calls.poll_task
            assert poller is not None
            await poller

            # Both successful batches include the already-stopped producer;
            # its activity lease cannot disappear just because Stop was signalled.
            assert [when for when, _keys in attempts] == [120, 145, 170, 190]
            assert [len(keys) for _when, keys in attempts] == [3, 3, 2, 2]
            assert all(cancellation_module._active_key("lease-stopped") in keys for _when, keys in attempts)
            assert all(call_id in active_calls.calls for call_id in ids)
            assert tokens["lease-stopped"].is_set()
            assert cancellation_module.cancelled_outcome(tokens["lease-stopped"]) == TERMINAL_OUTCOME_USER_STOPPED
            for call_id in ["lease-replaced", "lease-outage"]:
                assert tokens[call_id].is_set()
                assert cancellation_module.cancelled_outcome(tokens[call_id]) == TERMINAL_OUTCOME_INCOMPLETE
        finally:
            for call_id in ids:
                await deregister_call(call_id)
        assert (
            json.loads(redis.values[cancellation_module._active_key("lease-replaced")])["generation"] == "replacement"
        )
        assert cancellation_module._cancel_key("lease-stopped") in redis.values

    @pytest.mark.asyncio
    async def test_long_running_foreground_call_renews_visibility_and_observes_remote_stop(self, monkeypatch):
        redis = _FakeRedis()
        monkeypatch.setattr(redis_pool, "get_shared_redis", AsyncMock(return_value=redis))
        call_id = "old-attended-execution"
        generation = "live-owner"
        token = asyncio.Event()
        now = cancellation_module.time.monotonic()
        active_calls.calls[call_id] = cancellation_module._ActiveCall(
            token=token,
            registered_at=now - 25 * 3600,
            tenant="tenant-a",
            user_id="user-a",
            generation=generation,
            poll_distributed=True,
            renew_at=now - 1,
        )
        await redis.setex(
            cancellation_module._active_key(call_id),
            1,
            json.dumps({"tenant": "tenant-a", "user_id": "user-a", "generation": generation}),
        )
        renewals = []
        evaluate = redis.eval

        async def renew_then_remote_stop(script, key_count, key, owner, *args):
            result = await evaluate(script, key_count, key, owner, *args)
            if "redis.call('EXPIRE'" in script:
                renewals.append(args[0])
                assert await queue_call_cancellation(call_id, tenant="tenant-a", user_id="user-a") is True
            return result

        monkeypatch.setattr(redis, "eval", renew_then_remote_stop)
        ticks = 0

        async def poll_tick(_seconds):
            nonlocal ticks
            ticks += 1
            assert ticks <= 2, "The old live call did not observe remote Stop"

        monkeypatch.setattr(cancellation_module.asyncio, "sleep", poll_tick)

        await cancellation_module._poll_distributed_cancellations()

        assert renewals == [cancellation_module._DISTRIBUTED_CANCEL_TTL_SECONDS]
        assert token.is_set() is True
        assert active_calls.calls[call_id].token is token
        assert await deregister_call(call_id) is True
        assert cancellation_module._active_key(call_id) not in redis.values

    @pytest.mark.asyncio
    async def test_remote_blocked_cancel_preserves_terminal_outcome_on_receiving_worker(self, monkeypatch):
        redis = _FakeRedis()

        async def _get_redis():
            return redis

        monkeypatch.setattr(redis_pool, "get_shared_redis", _get_redis)
        await redis.setex(
            cancellation_module._active_key("remote-blocked"),
            3600,
            json.dumps({"tenant": "tenant-a", "user_id": "user-a", "generation": "gen-a"}),
        )

        assert (
            await cancel_call(
                "remote-blocked",
                tenant="tenant-a",
                user_id="user-a",
                terminal_outcome=TERMINAL_OUTCOME_BLOCKED,
            )
            is True
        )

        token = asyncio.Event()
        active_calls.calls["remote-blocked"] = cancellation_module._ActiveCall(
            token=token,
            registered_at=0,
            tenant="tenant-a",
            user_id="user-a",
            generation="gen-a",
            poll_distributed=True,
        )

        async def fast_sleep(_seconds):
            return None

        monkeypatch.setattr(cancellation_module.asyncio, "sleep", fast_sleep)
        await cancellation_module._poll_distributed_cancellations()

        assert token.is_set()
        assert OperationCancelled("remote-blocked").terminal_outcome == TERMINAL_OUTCOME_BLOCKED

    @pytest.mark.asyncio
    async def test_owner_scoped_cancel_queued_before_registration_is_observed_synchronously(self, monkeypatch):
        redis = _FakeRedis()

        async def _get_redis():
            return redis

        monkeypatch.setattr(redis_pool, "get_shared_redis", _get_redis)

        assert (
            await queue_call_cancellation(
                "pre-registered-call",
                tenant="tenant-a",
                user_id="user-a",
            )
            is True
        )

        token = await register_call("pre-registered-call", tenant="tenant-a", user_id="user-a")

        try:
            assert token.is_set()
            assert OperationCancelled("pre-registered-call").terminal_outcome == TERMINAL_OUTCOME_USER_STOPPED
        finally:
            await deregister_call("pre-registered-call")

    @pytest.mark.asyncio
    async def test_authorized_run_successor_reads_only_attributed_stop_across_generations(self, monkeypatch):
        redis = _FakeRedis()
        monkeypatch.setattr(redis_pool, "get_shared_redis", AsyncMock(return_value=redis))
        call_id = "retained-run-call"
        marker = cancellation_module._cancel_key(call_id)
        payload = {
            "generation": "dead-producer",
            "tenant": "tenant-a",
            "user_id": "user-a",
            "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
        }
        redis.values[marker] = json.dumps(payload)
        token = await register_call(call_id, tenant="tenant-a", user_id="user-a")
        try:
            # Ordinary call registration continues to refuse another generation's Stop.
            assert not token.is_set()
            read = cancellation_module.owned_call_cancellation_outcome
            assert await read(call_id, tenant="tenant-a", user_id="user-a") == TERMINAL_OUTCOME_USER_STOPPED
            assert await read(call_id, tenant="tenant-b", user_id="user-a") is None
            assert await read(call_id, tenant="tenant-a", user_id="user-b") is None
            redis.values[marker] = "dead-producer"
            assert await read(call_id, tenant="tenant-a", user_id="user-a") is None
            payload.pop("user_id")
            redis.values[marker] = json.dumps(payload)
            assert await read(call_id, tenant="tenant-a", user_id="user-a") is None
        finally:
            await deregister_call(call_id)

    @pytest.mark.asyncio
    async def test_pre_registration_cancel_marker_does_not_cross_owner_boundary(self, monkeypatch):
        redis = _FakeRedis()

        async def _get_redis():
            return redis

        monkeypatch.setattr(redis_pool, "get_shared_redis", _get_redis)
        await queue_call_cancellation(
            "reused-call-id",
            tenant="tenant-a",
            user_id="user-a",
        )

        token = await register_call("reused-call-id", tenant="tenant-b", user_id="user-b")

        try:
            assert not token.is_set()
        finally:
            await deregister_call("reused-call-id")

    @pytest.mark.asyncio
    async def test_legacy_generation_only_cancel_marker_remains_user_stopped(self, monkeypatch):
        redis = _FakeRedis()

        async def _get_redis():
            return redis

        monkeypatch.setattr(redis_pool, "get_shared_redis", _get_redis)
        await redis.setex(cancellation_module._cancel_key("legacy-cancel"), 3600, "gen-a")

        assert (
            await cancellation_module._distributed_cancel_outcome("legacy-cancel", "gen-a")
            == TERMINAL_OUTCOME_USER_STOPPED
        )

    @pytest.mark.asyncio
    async def test_malformed_distributed_terminal_outcome_does_not_cancel(self, monkeypatch):
        redis = _FakeRedis()

        async def _get_redis():
            return redis

        monkeypatch.setattr(redis_pool, "get_shared_redis", _get_redis)
        await redis.setex(
            cancellation_module._cancel_key("bad-outcome"),
            3600,
            json.dumps({"generation": "gen-a", "terminal_outcome": "not-a-contract-outcome"}),
        )

        assert await cancellation_module._distributed_cancel_outcome("bad-outcome", "gen-a") is None

    @pytest.mark.asyncio
    async def test_remote_cancel_returns_false_when_distributed_delivery_fails(self, monkeypatch):
        redis = _FakeRedis()

        async def _get_redis():
            return redis

        monkeypatch.setattr(redis_pool, "get_shared_redis", _get_redis)

        await redis.setex(
            cancellation_module._active_key("remote-undeliverable"),
            3600,
            json.dumps({"tenant": "tenant-a", "user_id": "user-a", "generation": "gen-a"}),
        )
        redis.raise_on_setex = True

        assert await cancel_call("remote-undeliverable", tenant="tenant-a", user_id="user-a") is False

    @pytest.mark.asyncio
    async def test_remote_cancel_returns_false_when_redis_disappears_before_delivery(self, monkeypatch):
        redis = _FakeRedis()
        await redis.setex(
            cancellation_module._active_key("remote-disappears"),
            3600,
            json.dumps({"tenant": "tenant-a", "user_id": "user-a", "generation": "gen-a"}),
        )
        redis_results = iter([redis, None])

        async def _get_redis():
            return next(redis_results)

        monkeypatch.setattr(redis_pool, "get_shared_redis", _get_redis)

        assert await cancel_call("remote-disappears", tenant="tenant-a", user_id="user-a") is False

    @pytest.mark.asyncio
    async def test_stale_distributed_cancel_marker_does_not_cancel_new_generation(self, monkeypatch):
        redis = _FakeRedis()

        async def _get_redis():
            return redis

        monkeypatch.setattr(redis_pool, "get_shared_redis", _get_redis)

        await redis.setex(
            cancellation_module._cancel_key("call-reused"),
            3600,
            json.dumps({"generation": "old-generation", "terminal_outcome": TERMINAL_OUTCOME_BLOCKED}),
        )
        token = await register_call("call-reused", tenant="tenant-a", user_id="user-a")

        try:
            await asyncio.sleep(0)
            assert token.is_set() is False
        finally:
            await deregister_call("call-reused")

    @pytest.mark.asyncio
    async def test_concurrent_access(self):
        """Test concurrent register-then-cancel operations don't corrupt state."""
        num_calls = 10
        call_ids = [f"concurrent-call-{i}" for i in range(num_calls)]

        async def register_and_cancel(call_id):
            token = await register_call(call_id)
            await asyncio.sleep(0.01)
            result = await cancel_call(call_id)
            return call_id, token, result

        results = await asyncio.gather(*[register_and_cancel(cid) for cid in call_ids])

        for _call_id, token, cancel_result in results:
            assert isinstance(token, asyncio.Event)
            assert token.is_set()
            assert cancel_result is True
