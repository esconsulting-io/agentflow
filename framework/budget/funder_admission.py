"""One provider permission per prepared attempt, with no SQL lease during Redis I/O."""

import asyncio
from dataclasses import dataclass
from decimal import Decimal
import uuid

import sqlalchemy as sa

from config import settings as config
from framework.billing.attempt_evidence import transition_attempt_in_session
from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.billing.attempt_price_snapshot import AttemptPriceSnapshot
from framework.billing.provider_dispatch_attempt import ProviderDispatchAttempt
from framework.budget.funder_authority import (
    AuthorityConflict,
    AuthorityUnavailable,
    FunderFence,
    FunderRedisAuthority,
    ReservationDenied,
)
from framework.budget.funder_delivery import (
    SessionFactory,
    bounded_session,
    enroll_funder_attempt_in_session,
    require_tenant,
)
from framework.budget.funder_runtime import load_runtime_fence
from framework.budget.identity import TenantShardIdentity
from framework.budget.principals import has_individual_budget
from framework.budget.run_budget import RunBudget, RunCounter, RunRedisCounter
from framework.budget.user_admission import lock_user_policy_in_session, user_cap_in_session
from framework.budget.user_redis import UserCounter, UserRedisCounter
from framework.logging.enhanced_logger import get_logger
from framework.utils.async_tasks import await_cancellation_safe

logger = get_logger()


def log_unenforced_budget(
    *, tenant_id: str, reason: str, attempt_id: str | None = None, accounting_available: bool = False
) -> None:
    if not accounting_available:
        logger.warning(
            "Chat continues without verified budget accounting; enforcement rollout is not ready",
            event="chat_budget_accounting_unavailable",
            data={
                "tenant_id": tenant_id,
                "attempt_id": attempt_id,
                "reason": reason,
                "enforced": False,
                "chat_budget_enforcement_enabled": False,
                "accounting_available": False,
            },
        )
    logger.warning(
        "Chat budget would block dispatch; enforcement is disabled",
        event="chat_budget_would_block",
        data={
            "tenant_id": tenant_id,
            "attempt_id": attempt_id,
            "reason": reason,
            "enforced": False,
            "chat_budget_enforcement_enabled": False,
            "accounting_available": accounting_available,
        },
    )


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
    fence = await load_runtime_fence(sessions, context=funding.context, instant=funding.captured_at)
    async with bounded_session(sessions) as session:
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
    """Read a run's cap and counter exactly as admission reserves against it."""
    shard = TenantShardIdentity.from_tenant_database(environment=config.settings.ENVIRONMENT, tenant_database=tenant_id)
    _, settled, reserved = await RunRedisCounter(authority.redis).read(RunCounter(shard, budget.run_id))
    return AdmissionLimit(cap_usd=budget.cap_usd, settled_usd=settled, held_usd=reserved)


async def claim_unenforced_attempt(sessions: SessionFactory, attempt: ProviderDispatchAttempt) -> None:
    """Claim once without budget permission; retain spend and request reconciliation.

    Disabling cap enforcement does not waive durable enrollment. A bound
    attempt retains its captured hold even when the Redis reserve response is
    lost; an unbound timeout would instead block the entire funding pool.
    """
    require_tenant(attempt.tenant_id)
    async with bounded_session(sessions) as session:
        row = (
            (
                await session.execute(
                    sa.text("""
            SELECT p.phase, p.budget_subject_key, p.budget_period_start, b.attempt_id AS binding_id
            FROM provider_attempt_evidence p LEFT JOIN funder_attempt_bindings b USING(attempt_id)
            WHERE p.attempt_id=:id AND p.tenant_name=:tenant AND p.usage_event_key=:key FOR UPDATE OF p
        """),
                    {"id": uuid.UUID(attempt.attempt_id), "tenant": attempt.tenant_id, "key": attempt.usage_event_key},
                )
            )
            .mappings()
            .one()
        )
        if row["phase"] != "pre_dispatch":
            raise AuthorityConflict("Attempt dispatch permission was already consumed")
        if row["binding_id"] is None:
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="rejected",
                payload={"reason": "admission_did_not_authorize_dispatch"},
            )
            await session.commit()
            raise AuthorityUnavailable("Provider dispatch requires a durable funder binding even with caps disabled")
        await session.execute(
            sa.text("""
            UPDATE funder_authorities AS a SET reconciled_at=NULL
            WHERE a.tenant_name=:tenant AND a.subject_key=:subject AND a.period_start=:period
                AND a.status<>'retired'
        """),
            {
                "tenant": attempt.tenant_id,
                "subject": row["budget_subject_key"],
                "period": row["budget_period_start"],
            },
        )
        changed = await transition_attempt_in_session(
            session,
            attempt_id=attempt.attempt_id,
            tenant_id=attempt.tenant_id,
            usage_event_key=attempt.usage_event_key,
            phase="dispatchable",
            payload={"budget_enforcement_enabled": False},
        )
        if not changed:
            raise AuthorityConflict("Attempt dispatch permission was already consumed")
        await session.commit()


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
    *,
    enforce: bool = True,
) -> bool:
    """Return whether Redis admission succeeded, not whether settlement is complete."""
    try:
        await _admit_prepared_attempt(sessions, authority, attempt, fence, enforce=enforce)
    except AuthorityConflict:
        raise
    except sa.exc.DBAPIError:
        # The failed admission transaction has rolled back. This invocation
        # never returned dispatch permission; retain a no-spend outcome rather
        # than leaving its prepared attempt stranded after a lock timeout.
        await await_cancellation_safe(_reject_before_dispatch(sessions, attempt))
        raise
    except (ReservationDenied, AuthorityUnavailable) as exc:
        if enforce:
            raise
        log_unenforced_budget(tenant_id=attempt.tenant_id, attempt_id=attempt.attempt_id, reason=str(exc))
        await claim_unenforced_attempt(sessions, attempt)
        return False
    else:
        if not enforce:
            logger.info(
                "Chat budget reservation recorded with enforcement disabled; inspect would-block events too",
                event="chat_budget_reservation_recorded",
                data={
                    "tenant_id": attempt.tenant_id,
                    "attempt_id": attempt.attempt_id,
                    "generation": str(fence.generation),
                    "enforced": False,
                },
            )
        return True


async def _admit_prepared_attempt(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    attempt: ProviderDispatchAttempt,
    fence: FunderFence,
    *,
    enforce: bool,
) -> None:
    """Return provider permission only after reserve + a single durable dispatch CAS.

    The attempt must contain a captured reservation; a chat priced at zero
    holds zero. Chat holds are request estimates, not certified worst-case
    spend bounds. A lost
    reserve reply is not permission: a no-spend transition fences this owner and
    the existing delivery worker releases any hold idempotently. An `existing`
    reservation belongs to another invocation and never authorizes a replay.
    """
    require_tenant(attempt.tenant_id)
    attempt_id = uuid.UUID(attempt.attempt_id)
    async with bounded_session(sessions) as session:
        row = (
            (
                await session.execute(
                    sa.text("""
                SELECT phase, evidence FROM provider_attempt_evidence
                WHERE attempt_id=:id AND tenant_name=:tenant AND usage_event_key=:key FOR UPDATE
            """),
                    {"id": attempt_id, "tenant": attempt.tenant_id, "key": attempt.usage_event_key},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None or row["phase"] != "pre_dispatch":
            raise AuthorityConflict("Admission requires an unclaimed pre-dispatch attempt")
        raw_snapshot = row["evidence"]["dispatch_evidence"].get("price_snapshot")
        snapshot = AttemptPriceSnapshot.from_payload(raw_snapshot) if raw_snapshot is not None else None
        if snapshot is None or (snapshot.conservative and snapshot.ceiling_usd <= 0):
            raise AuthorityConflict("Admission requires a captured request reservation")
        if not snapshot.conservative:
            from framework.billing.request_price_ceiling import (
                estimate_chat_reservation,
                estimate_image_reservation,
                estimate_provider_batch_reservation,
            )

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
        digest = await enroll_funder_attempt_in_session(
            session,
            tenant_id=attempt.tenant_id,
            attempt_id=attempt_id,
            fence=fence,
        )
        try:
            user_cap = await user_cap_in_session(session, funding=funding)
        except AuthorityConflict:
            raise
        except (ReservationDenied, AuthorityUnavailable) as exc:
            if not enforce:
                user_cap = None
                log_unenforced_budget(
                    tenant_id=attempt.tenant_id,
                    attempt_id=attempt.attempt_id,
                    reason=str(exc),
                    accounting_available=isinstance(exc, ReservationDenied),
                )
            else:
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
        await session.commit()
    try:
        if funding.run_budget is not None:
            # First, so a run's own cap denies before the monthly counters are touched.
            run_result = await RunRedisCounter(authority.redis).reserve(
                RunCounter(fence.shard, funding.run_budget.run_id),
                attempt_id,
                digest,
                snapshot.ceiling_usd,
                funding.run_budget.cap_usd,
                enforce=enforce,
            )
            if run_result == "applied_over_cap" and not enforce:
                log_unenforced_budget(
                    tenant_id=attempt.tenant_id,
                    attempt_id=attempt.attempt_id,
                    reason="run_capacity",
                    accounting_available=True,
                )
        if has_individual_budget(funding.principal_type, funding.user_id) and funding.user_id is not None:
            # Track users even when their cap is disabled. Financial charging
            # remains solely on the funder; this is an additional limit.
            user_result = await UserRedisCounter(authority.redis).reserve(
                UserCounter(fence.shard, fence.period_start, funding.user_id),
                attempt_id,
                digest,
                snapshot.ceiling_usd,
                user_cap if user_cap is not None else Decimal("90071992.54740991"),
                enforce=enforce and user_cap is not None,
            )
            if user_result == "applied_over_cap" and not enforce:
                log_unenforced_budget(
                    tenant_id=attempt.tenant_id,
                    attempt_id=attempt.attempt_id,
                    reason="user_capacity",
                    accounting_available=True,
                )
            logger.info(
                "User budget reservation recorded in Redis",
                event="user_budget_redis_reservation_recorded",
                data={
                    "tenant_id": attempt.tenant_id,
                    "attempt_id": attempt.attempt_id,
                    "period": str(fence.period_start),
                    "result": user_result,
                    "chat_budget_enforcement_enabled": enforce,
                    "user_cap_enabled": user_cap is not None,
                },
            )
        if enforce:
            reserved = await authority.reserve(fence, attempt_id, digest, snapshot.ceiling_usd)
        else:
            reserved = await authority.reserve(fence, attempt_id, digest, snapshot.ceiling_usd, enforce=False)
    except (ReservationDenied, AuthorityUnavailable, asyncio.CancelledError) as exc:
        if not enforce and not isinstance(exc, asyncio.CancelledError):
            raise
        await await_cancellation_safe(
            _reject_before_dispatch(
                sessions, attempt, unavailable_fence=fence if isinstance(exc, AuthorityUnavailable) else None
            )
        )
        raise
    if reserved == "applied_over_cap" and not enforce:
        log_unenforced_budget(
            tenant_id=attempt.tenant_id, attempt_id=attempt.attempt_id, reason="capacity", accounting_available=True
        )
    elif reserved != "applied":
        raise AuthorityConflict("Existing reservation does not grant another provider dispatch")
    try:
        async with bounded_session(sessions) as session:
            await lock_user_policy_in_session(session, funding=funding)
            # Same attempt -> authority lock order as enrollment and recovery.
            # Recheck after Redis: a policy/rebuild may have fenced the caller.
            await enroll_funder_attempt_in_session(
                session,
                tenant_id=attempt.tenant_id,
                attempt_id=attempt_id,
                fence=fence,
            )
            try:
                if await user_cap_in_session(session, funding=funding) != user_cap:
                    raise AuthorityUnavailable("User cap changed during admission; retry with current policy")
            except AuthorityConflict:
                raise
            except (ReservationDenied, AuthorityUnavailable) as exc:
                if enforce:
                    raise
                log_unenforced_budget(
                    tenant_id=attempt.tenant_id,
                    attempt_id=attempt.attempt_id,
                    reason=str(exc),
                    accounting_available=isinstance(exc, ReservationDenied),
                )
            changed = await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="dispatchable",
                payload={},
            )
            if not changed:
                raise AuthorityConflict("Attempt dispatch permission was already consumed")
            await session.commit()
    except (Exception, asyncio.CancelledError) as exc:
        if not enforce and isinstance(exc, (ReservationDenied, AuthorityUnavailable)):
            raise
        await await_cancellation_safe(_reject_before_dispatch(sessions, attempt))
        raise
