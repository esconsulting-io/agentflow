"""Configuration-only user admission reads; exposure lives in Redis."""

from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.budget.funder_authority import AuthorityUnavailable
from framework.budget.policy_store import ActiveBudgetPolicy, get_active_budget_policy_in_session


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
    policy = await get_active_budget_policy_in_session(session, policy_id=funding.context.policy_template_id)
    caps = await user_caps_in_session(session, policy=policy, user_ids=[funding.user_id])
    return caps[funding.user_id]


async def user_caps_in_session(
    session: AsyncSession, *, policy: ActiveBudgetPolicy, user_ids: Sequence[str]
) -> dict[str, Decimal | None]:
    """The exact policy/default/override resolution shared by admission and diagnostics."""
    if not policy.document.user_budget_enabled:
        return dict.fromkeys(user_ids)
    rows = (
        await session.execute(
            sa.text("SELECT user_id, monthly_budget_usd FROM user_budget_config WHERE user_id = ANY(:users)"),
            {"users": list(user_ids)},
        )
    ).mappings()
    overrides: dict[str, Decimal | None] = {row["user_id"]: row["monthly_budget_usd"] for row in rows}
    result = {}
    for user_id in user_ids:
        cap = overrides.get(user_id)
        if cap is None:
            cap = policy.document.user_monthly_cap_usd
        if cap is None:
            raise AuthorityUnavailable("Enabled user admission requires a configured cap")
        result[user_id] = cap
    return result
