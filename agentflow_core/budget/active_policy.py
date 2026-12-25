"""Read the active budget policy without importing the write and reconciliation paths."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
import sqlalchemy as sa

from agentflow_core.budget.policy import BudgetPolicyDocument


class BudgetPolicyNotProvisionedError(RuntimeError):
    """The requested registered policy has not been provisioned yet."""


class BudgetCapOverride(BaseModel):
    """Known saved intent; a present null means an explicit reset to default."""

    monthly_budget_usd: Decimal | None = Field(ge=Decimal("0"), allow_inf_nan=False)

    model_config = ConfigDict(extra="forbid", frozen=True)


@dataclass(frozen=True, slots=True)
class ActiveBudgetPolicy:
    policy_id: str
    version: int
    lock_version: int
    digest: str
    document: BudgetPolicyDocument
    cap_override: BudgetCapOverride | None = None


async def get_active_budget_policy_in_session(
    session: Any,
    *,
    policy_id: str,
) -> ActiveBudgetPolicy:
    """Read the current policy without mutating the chat hot path."""

    result = await session.execute(
        sa.text(
            """
            SELECT active.active_version, active.lock_version,
                   version.policy_digest, version.policy_document,
                   version.cap_override_known, version.cap_override_usd
            FROM budget_policy_active active
            JOIN budget_policy_versions version
              ON version.policy_id = active.policy_id
             AND version.version = active.active_version
            WHERE active.policy_id = :policy_id
            """
        ),
        {"policy_id": policy_id},
    )
    row = result.mappings().one_or_none()
    if row is None:
        raise BudgetPolicyNotProvisionedError(f"Active budget policy {policy_id!r} is not provisioned")
    return ActiveBudgetPolicy(
        policy_id=policy_id,
        version=int(row["active_version"]),
        lock_version=int(row["lock_version"]),
        digest=str(row["policy_digest"]),
        document=BudgetPolicyDocument.model_validate(row["policy_document"]),
        cap_override=(
            BudgetCapOverride(monthly_budget_usd=row["cap_override_usd"]) if row["cap_override_known"] else None
        ),
    )
