"""One provider permission per prepared attempt, with no SQL lease during Redis I/O."""

import asyncio
import uuid

import sqlalchemy as sa

from framework.billing.attempt_evidence import transition_attempt_in_session
from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.billing.attempt_price_snapshot import AttemptPriceSnapshot
from framework.billing.provider_dispatch_attempt import ProviderDispatchAttempt
from framework.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority, ReservationDenied
from framework.budget.funder_delivery import (
    SessionFactory,
    bounded_session,
    enroll_funder_attempt_in_session,
    require_tenant,
)
from framework.budget.user_admission import lock_user_policy_in_session, require_user_admission_in_session
from framework.utils.async_tasks import await_cancellation_safe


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
        if phase == "pre_dispatch":
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="rejected",
                payload={"reason": "admission_did_not_authorize_dispatch"},
            )
        if unavailable_fence is not None:
            # A failed Redis operation must not wait for the next hourly audit.
            # Only request an audit of this exact active generation; never
            # initialize state or supersede a policy/recovery owner here.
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
        await session.commit()


async def admit_prepared_attempt(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    attempt: ProviderDispatchAttempt,
    fence: FunderFence,
) -> None:
    """Return provider permission only after reserve + a single durable dispatch CAS.

    The attempt must contain a positive captured reservation. Chat holds are
    request estimates, not certified worst-case spend bounds. A lost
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
            raise AuthorityUnavailable("Admission requires an unclaimed pre-dispatch attempt")
        raw_snapshot = row["evidence"]["dispatch_evidence"].get("price_snapshot")
        snapshot = AttemptPriceSnapshot.from_payload(raw_snapshot) if raw_snapshot is not None else None
        if snapshot is None or snapshot.ceiling_usd <= 0:
            raise AuthorityUnavailable("Admission requires a positive captured request reservation")
        if not snapshot.conservative:
            from framework.billing.request_price_ceiling import estimate_chat_reservation

            estimate = row["evidence"]["dispatch_evidence"].get("reservation_estimate")
            if not isinstance(estimate, dict) or set(estimate) != {"input_tokens", "output_tokens"}:
                raise AuthorityUnavailable("Admission requires captured request estimate inputs")
            expected = estimate_chat_reservation(
                snapshot,
                input_tokens=estimate["input_tokens"],
                request_params={"max_tokens": estimate["output_tokens"]},
            )
            if expected.digest != snapshot.digest:
                raise AuthorityUnavailable("Captured reservation does not match the request estimate")
        funding = AttemptFundingEvidence.model_validate(row["evidence"]["dispatch_evidence"]["funding"])
        if funding.tenant_id != attempt.tenant_id:
            raise AuthorityUnavailable("Captured user admission tenant differs from the attempt")
        await lock_user_policy_in_session(session, funding=funding)
        digest = await enroll_funder_attempt_in_session(
            session,
            tenant_id=attempt.tenant_id,
            attempt_id=attempt_id,
            fence=fence,
        )
        try:
            await require_user_admission_in_session(session, funding=funding, period_start=fence.period_start)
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
        await session.commit()
    try:
        reserved = await authority.reserve(fence, attempt_id, digest, snapshot.ceiling_usd)
    except (ReservationDenied, AuthorityUnavailable, asyncio.CancelledError) as exc:
        await await_cancellation_safe(
            _reject_before_dispatch(
                sessions, attempt, unavailable_fence=fence if isinstance(exc, AuthorityUnavailable) else None
            )
        )
        raise
    if reserved != "applied":
        raise AuthorityUnavailable("Existing reservation does not grant another provider dispatch")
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
            await require_user_admission_in_session(session, funding=funding, period_start=fence.period_start)
            changed = await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="dispatchable",
                payload={},
            )
            if not changed:
                raise AuthorityUnavailable("Attempt dispatch permission was already consumed")
            await session.commit()
    except (Exception, asyncio.CancelledError):
        await await_cancellation_safe(_reject_before_dispatch(sessions, attempt))
        raise
