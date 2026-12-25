"""Configuration-only user admission reads; exposure lives in Redis."""

from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.budget.active_policy import ActiveBudgetPolicy, get_active_budget_policy_in_session
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.config.settings import LLM_BUDGET_PER_USER
from agentflow_core.plugins.budget_principals import has_individual_budget
from agentflow_core.utils.principal_ref import is_chat_bot_principal


async def lock_user_policy_in_session(session: AsyncSession, *, funding: AttemptFundingEvidence) -> None:
    """Shared policy lock follows the policy-editor order, never a per-user mutex."""
    if not has_individual_budget(funding.principal_type, funding.user_id):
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
    if not has_individual_budget(funding.principal_type, funding.user_id):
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
    bot_ids = {user_id for user_id in user_ids if is_chat_bot_principal(user_id)}
    if not policy.document.user_budget_enabled and not bot_ids:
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
        if not policy.document.user_budget_enabled and user_id not in bot_ids:
            result[user_id] = None
            continue
        cap = overrides.get(user_id)
        if cap is None:
            cap = policy.document.user_monthly_cap_usd
        if cap is None and user_id in bot_ids:
            cap = Decimal(str(LLM_BUDGET_PER_USER))
        if cap is None or not cap.is_finite() or cap < 0:
            raise AuthorityUnavailable("Enabled individual admission requires a finite nonnegative cap")
        result[user_id] = cap
    return result
