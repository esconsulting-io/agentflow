"""The refusal a bulk evaluation request gets when a budget it is admitted against cannot cover it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.error_codes import ErrorCode

if TYPE_CHECKING:
    from agentflow_core.app.endpoints.eval_run_responses import EvaluationBulkActionPreflightResponse


def require_bulk_action_headroom(preflight: EvaluationBulkActionPreflightResponse) -> None:
    """Refuse a bulk request whose limits cannot be read, or have nothing or less than its projected cost left."""
    unavailable = preflight.budget_unavailable_reason or (
        preflight.run_budget.unavailable_reason if preflight.run_budget is not None else None
    )
    if unavailable is not None:
        error_detail = {
            "message": f"Evaluation budget headroom cannot be read: {unavailable}",
            "would_run": preflight.count,
        }
        raise ApiError(
            503,
            ErrorCode.EVALUATION_BUDGET_UNAVAILABLE,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        )
    limits = {
        "run": preflight.run_budget.limit if preflight.run_budget is not None else None,
        "shared": preflight.shared_budget,
        "user": preflight.user_budget,
    }
    projected = preflight.projected_cost_usd
    exceeded = [
        {"budget": name, "cap_usd": str(limit.cap_usd), "remaining_usd": str(limit.remaining_usd)}
        for name, limit in limits.items()
        if limit is not None
        and (limit.remaining_usd <= 0 or (projected is not None and projected > limit.remaining_usd))
    ]
    if exceeded:
        error_detail = {
            "message": f"{preflight.count} attempts would run"
            + (f" at a projected {projected} USD" if projected is not None else "")
            + ", more than these budgets have left: "
            + ", ".join(f"{item['budget']} ({item['remaining_usd']} USD left)" for item in exceeded),
            "would_run": preflight.count,
            "projected_cost_usd": str(projected) if projected is not None else None,
            "budgets": exceeded,
        }
        raise ApiError(
            422,
            ErrorCode.EVALUATION_BUDGET_EXCEEDED,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        )
