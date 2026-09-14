"""User limits constrain admission without creating a second financial charge.

The prepared-attempt binding is the durable reservation journal. Serialize human
admissions with cap edits, and include every retained hold and terminal charge.
No Redis call or provider I/O occurs while the user lock is held. The dispatch
transaction repeats the check after the workspace Redis reservation.
"""

from datetime import date
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.budget.funder_authority import AuthorityUnavailable, ReservationDenied
from framework.budget.policy_store import get_active_budget_policy_in_session


async def lock_user_policy_in_session(session: AsyncSession, *, funding: AttemptFundingEvidence) -> None:
    """Use the policy-editor lock order: policy head before funder authority."""
    if funding.principal_type != "human":
        return
    if funding.context is None:
        raise AuthorityUnavailable("User admission requires captured funding context")
    policy = await session.scalar(
        sa.text("SELECT policy_id FROM budget_policy_active WHERE policy_id=:policy FOR SHARE"),
        {"policy": funding.context.policy_template_id},
    )
    if policy is None:
        raise AuthorityUnavailable("User admission requires a provisioned policy")


async def require_user_admission_in_session(
    session: AsyncSession, *, funding: AttemptFundingEvidence, period_start: date
) -> None:
    """Validate the bound attempt together with all other exposure for this user.

    Only committed bindings reserve capacity. A caller must commit its binding and
    this check in the same transaction, and reject before dispatch if the check
    fails. Terminal events replace holds; they are not added to ledger spend again.
    """
    if funding.principal_type != "human":
        return
    if funding.context is None:
        raise AuthorityUnavailable("User admission requires captured funding context")
    policy = await get_active_budget_policy_in_session(session, policy_id=funding.context.policy_template_id)
    if not policy.document.user_budget_enabled:
        return
    if funding.user_id is None:
        raise AuthorityUnavailable("User admission requires a verified human identity")
    # Same lock as set_user_monthly_budget, including deletion of an override.
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": "user_budget:" + funding.user_id},
    )
    override = await session.scalar(
        sa.text("SELECT monthly_budget_usd FROM user_budget_config WHERE user_id=:user"),
        {"user": funding.user_id},
    )
    cap = override if override is not None else policy.document.user_monthly_cap_usd
    if cap is None:
        raise AuthorityUnavailable("Enabled user admission requires a configured cap")
    exposure = await session.scalar(
        sa.text("""
            SELECT CASE WHEN EXISTS (
                SELECT 1 FROM provider_attempt_evidence p
                LEFT JOIN funder_attempt_bindings b ON b.attempt_id=p.attempt_id
                LEFT JOIN llm_usage_events u ON u.provider_attempt_id=p.attempt_id
                WHERE p.tenant_name=:tenant
                    AND coalesce(p.budget_period_start,
                        date_trunc('month',p.created_at AT TIME ZONE 'UTC')::date)=:period
                    AND p.evidence #>> '{dispatch_evidence,funding,user_id}'=:user
                    AND p.evidence #>> '{dispatch_evidence,funding,principal_type}'='human'
                    AND b.attempt_id IS NULL
                    AND NOT EXISTS (SELECT 1 FROM legacy_attempt_cutoff c WHERE c.attempt_id=p.attempt_id)
                    AND (p.phase IN ('dispatchable','unknown') OR
                         (p.phase='settled' AND u.provider_attempt_id IS NULL))
            ) THEN NULL ELSE coalesce(sum(amount), 0) END FROM (
                SELECT coalesce(terminal.budget_charge_usd, b.ceiling_usd) AS amount
                FROM provider_attempt_evidence p
                JOIN funder_attempt_bindings b ON b.attempt_id=p.attempt_id
                LEFT JOIN LATERAL (
                    SELECT budget_charge_usd FROM funder_delivery_events e
                    WHERE e.attempt_id=p.attempt_id ORDER BY sequence DESC LIMIT 1
                ) terminal ON true
                WHERE p.tenant_name=:tenant AND p.budget_period_start=:period AND b.period_start=:period
                    AND p.evidence #>> '{dispatch_evidence,funding,user_id}'=:user
                    AND p.evidence #>> '{dispatch_evidence,funding,principal_type}'='human'
                UNION ALL
                SELECT u.total_cost_usd + coalesce(adjustments.amount, 0) AS amount
                FROM llm_usage_events u
                LEFT JOIN LATERAL (
                    SELECT sum(amount_usd) AS amount FROM llm_usage_adjustments WHERE usage_event_id=u.id
                ) adjustments ON true
                WHERE u.tenant_name=:tenant AND u.user_id=:user
                    AND (u.principal_type='human' OR u.principal_type IS NULL)
                    AND coalesce(u.budget_period_start,
                        date_trunc('month',u.created_at AT TIME ZONE 'UTC')::date)=:period
                    AND NOT EXISTS (
                        SELECT 1 FROM funder_attempt_bindings b WHERE b.attempt_id=u.provider_attempt_id
                    )
            ) exposure
        """),
        {"tenant": funding.tenant_id, "user": funding.user_id, "period": period_start},
    )
    if exposure is None or Decimal(exposure) < 0:
        raise AuthorityUnavailable("User exposure cannot be established")
    if Decimal(exposure) > Decimal(cap):
        raise ReservationDenied("user_capacity")
