"""Configuration-only user admission reads; exposure lives in Redis."""

from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.budget.funder_authority import AuthorityUnavailable
from framework.budget.policy_store import get_active_budget_policy_in_session


async def lock_user_policy_in_session(session: AsyncSession, *, funding: AttemptFundingEvidence) -> None:
    """Shared policy lock follows the policy-editor order, never a per-user mutex."""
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


async def user_cap_in_session(session: AsyncSession, *, funding: AttemptFundingEvidence) -> Decimal | None:
    if funding.principal_type != "human":
        return None
    if funding.context is None or funding.user_id is None:
        raise AuthorityUnavailable("User admission requires captured context and verified identity")
    caps = await user_caps_in_session(
        session, policy_template_id=funding.context.policy_template_id, user_ids=[funding.user_id]
    )
    return caps[funding.user_id] if caps is not None else None


async def user_caps_in_session(
    session: AsyncSession, *, policy_template_id: str, user_ids: Sequence[str]
) -> dict[str, Decimal] | None:
    """Return the caps admission applies to these users, or None when user admission is disabled."""
    policy = await get_active_budget_policy_in_session(session, policy_id=policy_template_id)
    if not policy.document.user_budget_enabled:
        return None
    overrides = dict(
        (
            await session.execute(
                sa.text("SELECT user_id, monthly_budget_usd FROM user_budget_config WHERE user_id = ANY(:users)"),
                {"users": list(user_ids)},
            )
        ).all()
    )
    caps = {}
    for user_id in user_ids:
        cap = overrides.get(user_id)
        if cap is None:
            cap = policy.document.user_monthly_cap_usd
        if cap is None:
            raise AuthorityUnavailable("Enabled user admission requires a configured cap")
        caps[user_id] = Decimal(cap)
    return caps
