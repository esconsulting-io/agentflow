"""Role check shared by funder and user reconciliation."""

from typing import Any

import sqlalchemy as sa


async def require_recovery_role(session: Any) -> None:
    allowed = await session.scalar(
        sa.text("""
        SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='agentflow_budget_recovery'
                      AND pg_has_role(session_user, oid, 'MEMBER'))
    """)
    )
    if not allowed:
        raise PermissionError("Dedicated agentflow_budget_recovery role is required")
