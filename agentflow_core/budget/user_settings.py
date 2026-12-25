"""Read and audit per-user monthly cap overrides in the tenant database."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import bindparam, text as sa_text

from agentflow_core.budget.audit import audit_budget_change
from agentflow_core.database.connection import get_database
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.validation import is_unpadded_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

_MAX_UNFILTERED_USER_BUDGETS = 500


def _validate_user_id(user_id: str) -> str:
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("user_id must be a non-empty string")
    if not is_unpadded_str(user_id):
        raise ValueError("user_id must not contain leading or trailing whitespace")
    return user_id


async def list_user_monthly_budgets(
    user_ids: list[str] | None = None,
    *,
    limit: int = _MAX_UNFILTERED_USER_BUDGETS,
    session: AsyncSession | None = None,
) -> dict[str, Decimal | None]:
    """Return configured user cap overrides keyed by user id.

    When ``user_ids`` is provided, the result includes those users even when
    they do not have rows yet, with ``None`` values meaning "inherit default".
    Without ``user_ids``, only the most recently updated stored rows are
    returned, capped so an accidental unfiltered admin call cannot scan the
    whole tenant table.
    """
    if user_ids is not None:
        validated_ids = list(dict.fromkeys(_validate_user_id(user_id) for user_id in user_ids))
        if not validated_ids:
            return {}
    else:
        validated_ids = []
    resolved_limit = max(1, min(limit, _MAX_UNFILTERED_USER_BUDGETS))
    db = await get_database()
    async with session_scope(db, session) as scoped:
        if validated_ids:
            stmt = sa_text(
                """
                SELECT user_id, monthly_budget_usd
                FROM user_budget_config
                WHERE user_id IN :user_ids
                """
            ).bindparams(bindparam("user_ids", expanding=True))
            rows = (await scoped.execute(stmt, {"user_ids": validated_ids})).mappings().all()
        else:
            result = await scoped.execute(
                sa_text(
                    """
                    SELECT user_id, monthly_budget_usd
                    FROM user_budget_config
                    ORDER BY updated_at DESC
                    LIMIT :limit
                    """
                ),
                {"limit": resolved_limit},
            )
            rows = result.mappings().all()

    values = {str(row["user_id"]): row["monthly_budget_usd"] for row in rows}
    if validated_ids:
        for user_id in validated_ids:
            values.setdefault(user_id, None)
    return values


async def set_user_monthly_budget(
    user_id: str,
    value: Decimal | None,
    *,
    updated_by: str,
    request_id: str | None = None,
    reason: str = "Administrative user budget update",
    session: AsyncSession | None = None,
) -> Decimal | None:
    """Upsert a user's monthly LLM cap override and audit the change.

    A caller that passes ``session`` joins its open transaction and owns the commit.
    """
    validated_user_id = _validate_user_id(user_id)
    db = await get_database()
    async with write_scope(db, session) as scoped:
        await scoped.execute(
            sa_text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": "user_budget:" + validated_user_id},
        )
        old_value = await scoped.scalar(
            sa_text("SELECT monthly_budget_usd FROM user_budget_config WHERE user_id = :user_id"),
            {"user_id": validated_user_id},
        )
        if value is None:
            await scoped.execute(
                sa_text("DELETE FROM user_budget_config WHERE user_id = :user_id"),
                {"user_id": validated_user_id},
            )
            stored_value = None
        else:
            result = await scoped.execute(
                sa_text(
                    """
                    INSERT INTO user_budget_config (user_id, monthly_budget_usd, updated_by_user_id, updated_at)
                    VALUES (:user_id, :value, :updated_by, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET
                        monthly_budget_usd = EXCLUDED.monthly_budget_usd,
                        updated_by_user_id = EXCLUDED.updated_by_user_id,
                        updated_at = NOW()
                    RETURNING monthly_budget_usd
                    """
                ),
                {"user_id": validated_user_id, "value": value, "updated_by": updated_by},
            )
            stored_value = result.scalar_one()
        if old_value != stored_value:
            await audit_budget_change(
                scoped,
                resource_type="user_budget",
                resource_id=validated_user_id,
                actor_id=updated_by,
                request_id=request_id,
                reason=reason,
                old_value={"monthly_budget_usd": str(old_value)} if old_value is not None else None,
                new_value={"monthly_budget_usd": str(stored_value)} if stored_value is not None else None,
            )
    logger.info(
        f"User monthly budget updated: user_id={validated_user_id} value={stored_value} by={updated_by}",
        event="user_budget.updated",
        data={"user_id": validated_user_id, "monthly_budget_usd": stored_value, "updated_by": updated_by},
    )
    return stored_value
