"""Hold the PostgreSQL root-turn lease for one root turn of a conversation.

Foreground chat turns and background follow-ups take the same lease, so turns
on one conversation run one at a time while different conversations proceed in
parallel. The lease renews while its holder runs; protected root writes fence
their transaction against it (``conversation_root_turn_service``).

Callers acquire any worker capacity before entering ``hold_root_turn`` and
finalize every run they bound before it exits: a released lease means the turn
is settled, and only an expired owner is ever reaped.

Rolling deploys run this protocol beside pods that serialize root turns only
through a Redis key. Each holder therefore also holds that key, so both
protocols exclude each other (docs/root-turn-ownership.md).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
import time
from typing import Any
import uuid

from framework.database.connection import resolved_tenant_name
from framework.execution.root_turn_authority import (
    RootTurnAuthorityLost,
    RootTurnLease,
    bind_root_turn,
    current_root_turn,
)
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_root_turn_service import (
    ROOT_TURN_LEASE_SECONDS,
    ROOT_TURN_RENEWAL_SECONDS,
    acquire_root_turn,
    release_root_turn,
    renew_root_turn,
)
from framework.services.conversation_service import ConversationService
from framework.utils.redis_pool import get_shared_redis, redis_key_segment
from framework.utils.redis_scripts import get_redis_script

logger = get_logger()

ROOT_TURN_ACQUISITION_TIMEOUT_SECONDS = 960.0
_WAIT_STATUS_AFTER_SECONDS = 1.0
_POLL_INITIAL_SECONDS = 0.1
_POLL_MAX_SECONDS = 1.0
ROOT_TURN_RENEW_RETRY_INITIAL_SECONDS = 0.5
ROOT_TURN_RENEW_RETRY_MAX_SECONDS = 4.0
# Stop retrying while a renewal can still land before the conservative expiry.
ROOT_TURN_RENEW_EXPIRY_MARGIN_SECONDS = 10.0


class _LegacyTurnKey:
    """The Redis key that pods on the Redis-only protocol hold for a root turn."""

    def __init__(self, tenant_id: str, conversation_id: str) -> None:
        self.key = f"agentflow_conversation_follow_up_lock:{redis_key_segment(tenant_id)}:{conversation_id}"
        self.token = uuid.uuid4().hex
        self.ttl_ms = int(ROOT_TURN_LEASE_SECONDS * 1000)
        self._redis: Any | None = None

    async def claim(self) -> bool:
        """Return False only while a Redis-only pod holds the turn."""
        redis = await get_shared_redis()
        if redis is None:
            return True
        try:
            claimed = bool(await redis.set(self.key, self.token, px=self.ttl_ms, nx=True))
        except Exception as exc:  # noqa: BLE001 - the PostgreSQL lease alone still orders this protocol's turns
            logger.warning(
                "Legacy root-turn key unavailable; continuing under the PostgreSQL lease",
                event="root_turn.legacy_key_unavailable",
                data={"error_type": type(exc).__name__},
                exc_info=True,
            )
            return True
        if claimed:
            self._redis = redis
        return claimed

    async def renew(self) -> None:
        """Extend the key only while it still holds this owner's token, so a renewed turn never outlives it."""
        if self._redis is None:
            return
        renewed = await get_redis_script(
            self._redis,
            "if redis.call('get', KEYS[1]) == ARGV[1] then "
            "return redis.call('pexpire', KEYS[1], ARGV[2]) else return 0 end",
        )(keys=[self.key], args=[self.token, self.ttl_ms])
        if not renewed:
            raise RootTurnAuthorityLost("Root-turn compatibility key no longer belongs to this owner")

    async def release(self) -> None:
        redis, self._redis = self._redis, None
        if redis is None:
            return
        try:
            await get_redis_script(
                redis,
                "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
            )(keys=[self.key], args=[self.token])
        except Exception as exc:  # noqa: BLE001 - the key's TTL bounds a missed release
            logger.warning(
                "Legacy root-turn key release failed; it expires on its own",
                event="root_turn.legacy_key_release_failed",
                data={"error_type": type(exc).__name__},
                exc_info=True,
            )


class RootTurnBusy(TimeoutError):
    """Another owner kept the conversation's root turn for the whole acquisition window."""

    def __init__(self, conversation_id: str, waited_seconds: float) -> None:
        super().__init__(f"Timed out acquiring the root turn of conversation {conversation_id}")
        self.conversation_id = conversation_id
        self.waited_seconds = waited_seconds


async def _renew_lease(lease: RootTurnLease, legacy_key: _LegacyTurnKey) -> None:
    while True:
        await asyncio.sleep(ROOT_TURN_RENEWAL_SECONDS)
        delay = ROOT_TURN_RENEW_RETRY_INITIAL_SECONDS
        while True:
            started = time.monotonic()
            try:
                # Both claims must cover the next local validity window.
                await legacy_key.renew()
                await renew_root_turn(lease.authority)
            except RootTurnAuthorityLost as exc:
                lease.revoke(exc)
                return
            except Exception as exc:  # noqa: BLE001 - transient renewal failures retry until validity runs out
                if time.monotonic() + delay >= lease.valid_until - ROOT_TURN_RENEW_EXPIRY_MARGIN_SECONDS:
                    lease.revoke(exc)
                    return
                logger.warning(
                    "Root-turn renewal failed; retrying",
                    event="root_turn.renewal_retry",
                    data={
                        "conversation_id": lease.authority.conversation_id,
                        "generation": lease.authority.generation,
                        "error_type": type(exc).__name__,
                        "retry_in_seconds": delay,
                    },
                    exc_info=True,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, ROOT_TURN_RENEW_RETRY_MAX_SECONDS)
                continue
            # Request start is a conservative bound on the database's expiry.
            lease.valid_until = started + ROOT_TURN_LEASE_SECONDS
            break


@contextlib.asynccontextmanager
async def hold_root_turn(
    *,
    tenant_id: str,
    conversation_id: str,
    run_id: str | None = None,
    approval_resume_job_id: str | None = None,
    continuation_job_id: str | None = None,
    on_wait: Callable[[], Awaitable[None]] | None = None,
    acquisition_timeout_seconds: float | None = None,
) -> AsyncIterator[RootTurnLease]:
    """Acquire exact root authority; callers bind it in the consuming task.

    ``run_id`` is bound to the acquired generation. ``on_wait`` runs once when
    acquisition has waited ``_WAIT_STATUS_AFTER_SECONDS`` behind another owner.
    ``acquisition_timeout_seconds`` defaults to ``ROOT_TURN_ACQUISITION_TIMEOUT_SECONDS``;
    zero tries once and raises ``RootTurnBusy``.
    """
    if acquisition_timeout_seconds is None:
        acquisition_timeout_seconds = ROOT_TURN_ACQUISITION_TIMEOUT_SECONDS
    if acquisition_timeout_seconds < 0:
        raise ValueError("acquisition_timeout_seconds must not be negative")
    # The lease always acts on the resolved tenant database; the named tenant must be that one.
    if tenant_id != resolved_tenant_name():
        raise ValueError("Root-turn ownership requires the exact canonical tenant")
    if not conversation_id:
        raise ValueError("Root-turn ownership requires a conversation")
    began = time.monotonic()
    deadline = began + acquisition_timeout_seconds
    attempt_id = uuid.uuid4().hex
    legacy_key = _LegacyTurnKey(tenant_id, conversation_id)
    poll = _POLL_INITIAL_SECONDS
    waiting_announced = False
    while True:
        started = time.monotonic()
        grant = None
        if await legacy_key.claim():
            try:
                grant = await acquire_root_turn(
                    conversation_id,
                    attempt_id,
                    run_id=run_id,
                    approval_resume_job_id=approval_resume_job_id,
                    continuation_job_id=continuation_job_id,
                )
            finally:
                if grant is None:
                    await legacy_key.release()
        if grant is not None:
            break
        now = time.monotonic()
        if now >= deadline:
            raise RootTurnBusy(conversation_id, now - began)
        sleep_for = min(poll, deadline - now)
        if on_wait is not None and not waiting_announced:
            if now - began >= _WAIT_STATUS_AFTER_SECONDS:
                waiting_announced = True
                await on_wait()
            else:
                # Retry exactly at the threshold so a real wait is announced on time.
                sleep_for = min(sleep_for, began + _WAIT_STATUS_AFTER_SECONDS - now)
        await asyncio.sleep(sleep_for)
        poll = min(poll * 2, _POLL_MAX_SECONDS)
    lease = RootTurnLease(
        grant.authority,
        started + ROOT_TURN_LEASE_SECONDS,
        unconsumed_receipt_seqs=set(grant.unconsumed_receipt_seqs),
        run_id=grant.run_id,
        root_call_id=grant.root_call_id,
    )
    heartbeat = asyncio.create_task(_renew_lease(lease, legacy_key), name=f"root_turn_renew_{conversation_id}")
    try:
        if grant.replaced_expired_owner:
            await ConversationService.reap_orphaned_runs(conversation_id)
        lease.check()
        yield lease
        lease.check()
    except asyncio.CancelledError:
        if lease.lost is not None:
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()
            raise RootTurnAuthorityLost("Root turn cancelled after authority loss") from lease.lost
        raise
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        try:
            await _release(lease)
        finally:
            await legacy_key.release()


async def _release(lease: RootTurnLease) -> None:
    """Release without masking the turn's outcome; a failed release expires with the lease."""
    if lease.preserved_for_recovery:
        return  # The exact expired predecessor is the recovery ticket's adoption evidence.
    try:
        # Release even after a local revocation: the database may still name this owner.
        await release_root_turn(lease.authority)
    except RootTurnAuthorityLost as exc:
        # A successor's generation must never be released by this owner.
        lease.revoke(exc)
    except Exception as exc:  # noqa: BLE001 - the turn is settled; an unreleased lease expires on its own
        logger.warning(
            "Root-turn release failed; the lease will expire",
            event="root_turn.release_failed",
            data={
                "conversation_id": lease.authority.conversation_id,
                "generation": lease.authority.generation,
                "error_type": type(exc).__name__,
            },
            exc_info=True,
        )
    finally:
        if lease.lost is None:
            lease.released = True


__all__ = ["ROOT_TURN_ACQUISITION_TIMEOUT_SECONDS", "RootTurnBusy", "hold_root_turn"]


async def truncate_from_user_part(
    conversation_id: str, part_id: str, *, preserve_part_id: str | None = None
) -> tuple[int, bool]:
    """Replace one user turn's tail under root ownership and invalidate its covered checkpoint.

    Regeneration reuses its actual root lease. Manual truncation acquires the same lease without
    inventing a conversation run; its caller holds admission while cancelling earlier runs.
    """

    async def apply() -> tuple[int, bool]:
        part = await ConversationService.get_conversation_part(part_id, conversation_id=conversation_id)
        if part is None or part.part_type != "user" or part.parent_call_id is not None or part.replaced_at is not None:
            return 0, False
        conversation = await ConversationService.get_conversation(conversation_id)
        if conversation is None:
            raise ValueError("Conversation disappeared during truncation")
        checkpoint = conversation.metadata.get(ConversationService.MEMORY_CHECKPOINT_METADATA_KEY)
        covered = checkpoint.get("covered_until_seq") if isinstance(checkpoint, dict) else None
        invalidated = isinstance(covered, int) and part.seq <= covered
        count = await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id, from_seq=part.seq, preserve_part_id=preserve_part_id
        )
        if not count:
            return 0, False
        return count, invalidated

    lease = current_root_turn()
    if lease is not None:
        if lease.authority.conversation_id != conversation_id:
            raise ValueError("Truncation belongs to a different root turn")
        lease.check()
        return await apply()

    tenant = resolved_tenant_name()
    if tenant is None:
        raise ValueError("Truncation requires a tenant")
    async with hold_root_turn(
        tenant_id=tenant, conversation_id=conversation_id, acquisition_timeout_seconds=0
    ) as lease:
        with bind_root_turn(lease):
            return await apply()
