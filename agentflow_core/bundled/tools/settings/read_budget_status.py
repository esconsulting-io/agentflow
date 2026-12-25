"""Context-bound read-only budget status for runtime agents."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.budget.status import load_budget_status_inputs_in_session, read_context_budget_status
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_sessions import (
    RuntimeSessionReplayError,
    revalidate_runtime_principal_in_session,
)
from agentflow_core.utils.db_session import session_scope

_TOOL_NAME = "read_budget_status"


class ReadBudgetStatusResult(BaseModel):
    """Privacy-bounded status for the budget attached to this execution."""

    model_config = ConfigDict(extra="forbid", strict=True)

    state: Literal["allowed", "near_exhaustion", "denied"]
    category: Literal["monthly_llm_budget"] = "monthly_llm_budget"
    period_start: str


@tool(
    name=_TOOL_NAME,
    label="Read Budget Status",
    description=(
        "Read the coarse monthly LLM budget state bound to this authenticated runtime context. Returns only allowed, "
        "near_exhaustion, or denied and the period; it cannot select another account, reveal financial amounts, or "
        "change policy."
    ),
    tags=["budget", "cost", "status", "read"],
    group="Settings",
    icon="currency_dollar",
    auth="user",
    evictable=True,
    cache="never",
)
async def read_budget_status(*, runtime: ToolRuntimeContext) -> ReadBudgetStatusResult:
    """Read coarse hard-stop state for the current trusted budget context."""

    principal = get_auth_principal()
    if principal is None or runtime.budget_context is None:
        raise ToolError("Budget status requires an authenticated runtime context.", tool_name=_TOOL_NAME)
    if principal.runtime_budget_context != runtime.budget_context:
        raise ToolError("Budget status context is stale or invalid.", tool_name=_TOOL_NAME)

    try:
        database = await get_database()
        async with session_scope(database, None) as session:
            await revalidate_runtime_principal_in_session(session, principal=principal)
            inputs = await load_budget_status_inputs_in_session(
                session,
                budget_context=runtime.budget_context,
            )
        # The funder authority read is Redis I/O; it runs after the SQL session is released.
        status = await read_context_budget_status(inputs)
    except RuntimeSessionReplayError as exc:
        raise ToolError("Budget status context is stale or invalid.", tool_name=_TOOL_NAME) from exc
    except (SQLAlchemyError, TypeError, ValueError, RuntimeError) as exc:
        raise ToolError("Budget status is temporarily unavailable.", tool_name=_TOOL_NAME) from exc

    return ReadBudgetStatusResult(
        state=status.state,
        period_start=status.period_start,
    )


__all__ = ["ReadBudgetStatusResult", "read_budget_status"]
