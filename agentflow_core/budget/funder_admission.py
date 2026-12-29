"""One provider permission per prepared attempt, with no SQL lease during Redis I/O."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from agentflow_core.budget import funder_first_use
from agentflow_core.budget.attempt_evidence import claim_prepared_attempt_in_session, transition_attempt_in_session
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.funder_authority import (
    AuthorityConflict,
    AuthorityUnavailable,
    FunderFence,
    FunderRedisAuthority,
    ReservationDenied,
)
from agentflow_core.budget.funder_delivery import (
    SessionFactory,
    bounded_session,
    enroll_locked_funder_attempt_in_session,
    require_tenant,
    verify_funder_enrollment_in_session,
)
from agentflow_core.budget.funder_runtime import (
    AuthorityInitializing,
    AuthorityNotEnrolled,
    load_runtime_fence_in_session,
)
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.member_first_use import open_unused_run_projection, open_unused_user_projection
from agentflow_core.budget.provider_dispatch_attempt import (
    ProviderDispatchAttempt,
    observe_prepared_provider_dispatch_attempt,
    prepare_provider_dispatch_attempt_in_session,
)
from agentflow_core.budget.request_price_ceiling import (
    estimate_chat_reservation,
    estimate_image_reservation,
    estimate_provider_batch_reservation,
)
from agentflow_core.budget.run_budget import RunCounter, RunRedisCounter, active_run_id
from agentflow_core.budget.user_admission import lock_user_policy_in_session, user_cap_in_session
from agentflow_core.budget.user_redis import (
    MemberProjectionMissing,
    UserCounter,
    UserRedisCounter,
    reserve_when_available,
)
from agentflow_core.config.settings import settings as config
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import RunBudget
from agentflow_core.plugins.budget_principals import has_individual_budget
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceSnapshot
from agentflow_core.utils.async_tasks import await_cancellation_safe
from agentflow_core.utils.loop_local import LoopKeyed
from agentflow_core.utils.usd import MAX_COUNTER_USD

logger = get_logger()


@dataclass(frozen=True, slots=True)
class AdmissionLimit:
    """One cap and its counter: exact settled charges and holds on calls with no exact charge yet.

    A hold is a pre-dispatch estimate kept for a call that may have spent money;
    it is never a cost. Remaining is what admission would still reserve against.
    """

    cap_usd: Decimal
    settled_usd: Decimal
    held_usd: Decimal

    @property
    def remaining_usd(self) -> Decimal:
        return max(Decimal(0), self.cap_usd - self.settled_usd - self.held_usd)


@dataclass(frozen=True, slots=True)
class AdmissionHeadroom:
    """The limits every provider call is admitted against, read without reserving."""

    funder: AdmissionLimit
    user: AdmissionLimit | None


async def read_admission_headroom(
    sessions: SessionFactory, authority: FunderRedisAuthority, *, funding: AttemptFundingEvidence
) -> AdmissionHeadroom:
    """Read the funder and user limits admission would apply to this principal now.

    Uses the same fence, user-cap resolution and Redis counters as
    ``_admit_prepared_attempt``. Raises ``AuthorityUnavailable`` wherever
    admission would refuse dispatch for an unavailable authority.
    """
    if funding.context is None:
        raise AuthorityUnavailable("Budget headroom requires a trusted funding context")
    async with bounded_session(sessions) as session:
        fence = await load_runtime_fence_in_session(session, context=funding.context, instant=funding.captured_at)
        user_cap = await user_cap_in_session(session, funding=funding)
    funder = await authority.read(fence)
    user = None
    if user_cap is not None and funding.user_id is not None:
        _, settled, reserved = await UserRedisCounter(authority.redis).read(
            UserCounter(fence.shard, fence.period_start, funding.user_id)
        )
        user = AdmissionLimit(cap_usd=user_cap, settled_usd=settled, held_usd=reserved)
    return AdmissionHeadroom(
        funder=AdmissionLimit(cap_usd=fence.cap_usd, settled_usd=funder.settled_usd, held_usd=funder.reserved_usd),
        user=user,
    )


async def read_run_headroom(authority: FunderRedisAuthority, *, tenant_id: str, budget: RunBudget) -> AdmissionLimit:
    """Read a run's cap and counter exactly as admission checks them; including outstanding provider reservations."""
    shard = TenantShardIdentity.from_tenant_database(environment=config.ENVIRONMENT, tenant_database=tenant_id)
    _, settled, reserved = await RunRedisCounter(authority.redis).read(RunCounter(shard, budget.run_id))
    return AdmissionLimit(cap_usd=budget.cap_usd, settled_usd=settled, held_usd=reserved)


async def _reject_before_dispatch(
    sessions: SessionFactory, attempt: ProviderDispatchAttempt, *, unavailable_fence: FunderFence | None = None
) -> None:
    """Persist no-spend and its delivery together; do not guess the Redis result."""
    require_tenant(attempt.tenant_id)
    async with bounded_session(sessions) as session:
        phase = await session.scalar(
            sa.text("""
                SELECT phase FROM provider_attempt_evidence
                WHERE attempt_id=:id AND tenant_name=:tenant AND usage_event_key=:key FOR UPDATE
            """),
            {"id": uuid.UUID(attempt.attempt_id), "tenant": attempt.tenant_id, "key": attempt.usage_event_key},
        )
        if unavailable_fence is not None:
            # A failed Redis operation must not wait for the next hourly audit.
            # Only request an audit of this exact active generation; never
            # initialize state or supersede a policy/recovery owner here. Lock
            # the authority before appending the outcome, which takes FOR SHARE
            # on the same row; SHARE-then-UPDATE deadlocks with concurrent rejects.
            await session.execute(
                sa.text("""
                    UPDATE funder_authorities SET reconciled_at=NULL
                    WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period
                        AND generation=:generation AND policy_digest=:digest AND status='active'
                """),
                {
                    "tenant": attempt.tenant_id,
                    "subject": unavailable_fence.subject_key,
                    "period": unavailable_fence.period_start,
                    "generation": unavailable_fence.generation,
                    "digest": unavailable_fence.policy_digest,
                },
            )
        if phase == "pre_dispatch":
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="rejected",
                payload={"reason": "admission_did_not_authorize_dispatch"},
            )
        await session.commit()


async def admit_prepared_attempt(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    attempt: ProviderDispatchAttempt,
    fence: FunderFence,
) -> None:
    """Return once Redis admission granted provider permission; settlement is not yet complete."""
    try:
        await _admit_prepared_attempt(sessions, authority, attempt, fence)
    except AuthorityConflict:
        raise
    except DBAPIError:
        # The failed admission transaction has rolled back. This invocation
        # never returned dispatch permission; retain a no-spend outcome rather
        # than leaving its prepared attempt stranded after a lock timeout.
        await await_cancellation_safe(_reject_before_dispatch(sessions, attempt))
        raise


async def _reserve_opening_unused_projection(
    reserve: Callable[[], Awaitable[str]], open_unused: Callable[[], Awaitable[bool]]
) -> str:
    """Reserve once; a missing projection with no recorded exposure is opened empty and reserved again."""
    try:
        return await reserve()
    except MemberProjectionMissing:
        if not await open_unused():
            raise
    return await reserve()


async def _admit_prepared_attempt(
    sessions: SessionFactory, authority: FunderRedisAuthority, attempt: ProviderDispatchAttempt, fence: FunderFence
) -> None:
    require_tenant(attempt.tenant_id)
    async with bounded_session(sessions) as session:
        row = (
            (
                await session.execute(
                    sa.text("""
                SELECT attempt_id, tenant_name, budget_subject_key, budget_period_start,
                       evidence_digest, reserved_ceiling_usd, phase, evidence FROM provider_attempt_evidence
                WHERE attempt_id=:id AND tenant_name=:tenant AND usage_event_key=:key FOR UPDATE
            """),
                    {"id": uuid.UUID(attempt.attempt_id), "tenant": attempt.tenant_id, "key": attempt.usage_event_key},
                )
            )
            .mappings()
            .one_or_none()
        )
        prepared = await _capture_admission_in_session(session, attempt, fence, row)
        await session.commit()
    await _reserve_and_claim(sessions, authority, prepared)


@dataclass(frozen=True, slots=True)
class _PreparedAdmission:
    attempt: ProviderDispatchAttempt
    fence: FunderFence
    snapshot: AttemptPriceSnapshot
    funding: AttemptFundingEvidence
    digest: str
    user_cap: Decimal | None


async def _capture_admission_in_session(
    session: Any, attempt: ProviderDispatchAttempt, fence: FunderFence, row: sa.RowMapping | None
) -> _PreparedAdmission:
    if row is None or row["phase"] != "pre_dispatch":
        raise AuthorityConflict("Admission requires an unclaimed pre-dispatch attempt")
    raw_snapshot = row["evidence"]["dispatch_evidence"].get("price_snapshot")
    snapshot = AttemptPriceSnapshot.from_payload(raw_snapshot) if raw_snapshot is not None else None
    if snapshot is None or (snapshot.conservative and snapshot.ceiling_usd <= 0):
        raise AuthorityConflict("Admission requires a captured request reservation")
    if not snapshot.conservative:
        estimate = row["evidence"]["dispatch_evidence"].get("reservation_estimate")
        if not isinstance(estimate, dict):
            raise AuthorityConflict("Admission requires captured request estimate inputs")
        if snapshot.operation == "image_generation":
            expected = estimate_image_reservation(snapshot, estimate)
        elif set(estimate) == {"input_tokens", "output_tokens"}:
            expected = estimate_chat_reservation(
                snapshot,
                input_tokens=estimate["input_tokens"],
                request_params={"max_tokens": estimate["output_tokens"]},
            )
        elif set(estimate) == {"item_input_tokens", "output_tokens"}:
            expected = estimate_provider_batch_reservation(
                snapshot,
                item_input_tokens=estimate["item_input_tokens"],
                output_tokens=estimate["output_tokens"],
            )
        else:
            raise AuthorityConflict("Admission requires captured request estimate inputs")
        if expected.digest != snapshot.digest:
            raise AuthorityConflict("Captured reservation does not match the request estimate")
    funding = AttemptFundingEvidence.model_validate(row["evidence"]["dispatch_evidence"]["funding"])
    if funding.tenant_id != attempt.tenant_id:
        raise AuthorityConflict("Captured user admission tenant differs from the attempt")
    await lock_user_policy_in_session(session, funding=funding)
    digest = await enroll_locked_funder_attempt_in_session(session, row, fence)
    try:
        user_cap = await user_cap_in_session(session, funding=funding)
    except AuthorityConflict:
        raise
    except (ReservationDenied, AuthorityUnavailable):
        await transition_attempt_in_session(
            session,
            attempt_id=attempt.attempt_id,
            tenant_id=attempt.tenant_id,
            usage_event_key=attempt.usage_event_key,
            phase="rejected",
            payload={"reason": "user_admission_did_not_authorize_dispatch"},
        )
        await session.commit()
        raise
    return _PreparedAdmission(attempt, fence, snapshot, funding, digest, user_cap)


_run_admissions: LoopKeyed[tuple[str, str], asyncio.Lock] = LoopKeyed(asyncio.Lock)


async def prepare_and_admit_provider_attempt(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    *,
    tenant_id: str,
    usage_event_key: str,
    dispatch_evidence: dict[str, Any],
) -> ProviderDispatchAttempt:
    """Commit one new intent and its validated enrollment before reserving in Redis.

    First use rolls back preparation before the existing single-flight initializer runs.
    No database lease survives a Redis operation. Current policy locks, estimates and final
    dispatch CAS remain shared with admission of already-prepared attempts.
    """

    require_tenant(tenant_id)
    captured = AttemptFundingEvidence.model_validate(dispatch_evidence["funding"])
    context = captured.context
    if context is None:
        raise AuthorityUnavailable("Redis admission requires a trusted funding context")

    async def prepare() -> _PreparedAdmission:
        async with bounded_session(sessions) as session:
            attempt, inserted = await prepare_provider_dispatch_attempt_in_session(
                session,
                tenant_id=tenant_id,
                usage_event_key=usage_event_key,
                dispatch_evidence=dispatch_evidence,
                now=captured.captured_at,
            )
            fence = await load_runtime_fence_in_session(session, context=context, instant=captured.captured_at)
            prepared = await _capture_admission_in_session(session, attempt, fence, inserted)
            await session.commit()
        observe_prepared_provider_dispatch_attempt(attempt)
        return prepared

    async def admit() -> ProviderDispatchAttempt:
        try:
            prepared = await prepare()
        except (AuthorityNotEnrolled, AuthorityInitializing):
            await funder_first_use.ensure_runtime_fence(
                sessions, authority, context=context, instant=captured.captured_at
            )
            prepared = await prepare()
        await _reserve_and_claim(sessions, authority, prepared)
        return prepared.attempt

    run_id = captured.run_budget.run_id if captured.run_budget else active_run_id.get()
    if run_id is None:
        return await admit()
    # Reconciliation reserves the full ceiling of every enrolled intent. Queue
    # siblings before enrollment so waiting calls cannot block each other.
    async with _run_admissions.get((tenant_id, run_id)):
        return await admit()


async def _reserve_and_claim(
    sessions: SessionFactory, authority: FunderRedisAuthority, prepared: _PreparedAdmission
) -> None:
    attempt, fence, snapshot, funding = prepared.attempt, prepared.fence, prepared.snapshot, prepared.funding
    digest, user_cap = prepared.digest, prepared.user_cap
    attempt_id = uuid.UUID(attempt.attempt_id)
    try:
        if funding.run_budget is not None:
            run_budget = funding.run_budget

            async def admit_run() -> str:
                return await RunRedisCounter(authority.redis).admit(
                    RunCounter(fence.shard, run_budget.run_id),
                    attempt_id,
                    digest,
                    snapshot.ceiling_usd,
                    run_budget.cap_usd,
                )

            # First, so a run's own cap denies before the monthly counters are touched.
            await _reserve_opening_unused_projection(
                admit_run,
                lambda: open_unused_run_projection(sessions, authority, tenant_id=attempt.tenant_id, shard=fence.shard),
            )
        if has_individual_budget(funding.principal_type, funding.user_id) and funding.user_id is not None:
            user_id = funding.user_id

            async def reserve_user() -> str:
                # Track users even when their cap is disabled. Financial charging
                # remains solely on the funder; this is an additional limit.
                users = UserRedisCounter(authority.redis)
                counter = UserCounter(fence.shard, fence.period_start, user_id)
                if user_cap is not None and active_run_id.get() is not None:
                    return await users.admit(counter, attempt_id, digest, snapshot.ceiling_usd, user_cap)
                return await users.reserve(
                    counter,
                    attempt_id,
                    digest,
                    snapshot.ceiling_usd,
                    user_cap if user_cap is not None else MAX_COUNTER_USD,
                    enforce=user_cap is not None,
                )

            user_result = await _reserve_opening_unused_projection(
                reserve_user,
                lambda: open_unused_user_projection(
                    sessions,
                    authority,
                    tenant_id=attempt.tenant_id,
                    shard=fence.shard,
                    period_start=fence.period_start,
                ),
            )
            logger.info(
                "User budget reservation recorded in Redis",
                event="user_budget_redis_reservation_recorded",
                data={
                    "tenant_id": attempt.tenant_id,
                    "attempt_id": attempt.attempt_id,
                    "period": str(fence.period_start),
                    "result": user_result,
                    "user_cap_enabled": user_cap is not None,
                },
            )

        async def settled() -> Decimal:
            return (await authority.read(fence)).settled_usd

        async def reserve() -> str:
            return await authority.reserve(fence, attempt_id, digest, snapshot.ceiling_usd)

        if active_run_id.get() is not None or funding.run_budget is not None:
            reserved = await reserve_when_available(reserve, settled, snapshot.ceiling_usd, fence.cap_usd)
        else:
            reserved = await reserve()
    except (ReservationDenied, AuthorityUnavailable, asyncio.CancelledError) as exc:
        await await_cancellation_safe(
            _reject_before_dispatch(
                sessions, attempt, unavailable_fence=fence if isinstance(exc, AuthorityUnavailable) else None
            )
        )
        raise
    if reserved != "applied":
        raise AuthorityConflict("Existing reservation does not grant another provider dispatch")
    try:
        async with bounded_session(sessions) as session:
            await lock_user_policy_in_session(session, funding=funding)
            # Same attempt -> authority lock order as enrollment and recovery.
            # Recheck after Redis: a policy/rebuild may have fenced the caller.
            await verify_funder_enrollment_in_session(
                session,
                tenant_id=attempt.tenant_id,
                attempt_id=attempt_id,
                fence=fence,
            )
            if await user_cap_in_session(session, funding=funding) != user_cap:
                raise AuthorityUnavailable("User cap changed during admission; retry with current policy")
            changed = await claim_prepared_attempt_in_session(
                session, attempt_id=attempt_id, tenant_id=attempt.tenant_id, usage_event_key=attempt.usage_event_key
            )
            if not changed:
                raise AuthorityConflict("Attempt dispatch permission was already consumed")
            await session.commit()
    except (Exception, asyncio.CancelledError):
        await await_cancellation_safe(_reject_before_dispatch(sessions, attempt))
        raise
