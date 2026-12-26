from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from agentflow_core.app.endpoints.eval_report_responses import budget_limit_response, evaluation_judge_response
from agentflow_core.app.endpoints.eval_request_models import (
    EvaluationMonthlyBudgetResponse,
    EvaluationRunBudgetResponse,
)
from agentflow_core.app.endpoints.eval_run_responses import EvaluationBulkActionPreflightResponse
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.funder_admission import read_admission_headroom, read_run_headroom
from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.funder_runtime import runtime_authority
from agentflow_core.database.connection import get_async_session
from agentflow_core.evals.run_models import EvaluationBulkKind, EvaluationModelConfig
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.budget_context import RunBudget


async def run_budget_response(run: Any, tenant_id: str) -> EvaluationRunBudgetResponse | None:
    """The run cap's live counter, or ``None`` when the run has no cap."""
    if run.max_cost_usd is None:
        return None
    try:
        limit = await read_run_headroom(
            runtime_authority(), tenant_id=tenant_id, budget=RunBudget(run_id=run.id, cap_usd=run.max_cost_usd)
        )
    except AuthorityUnavailable as exc:
        return EvaluationRunBudgetResponse(status="unavailable", unavailable_reason=str(exc), limit=None)
    return EvaluationRunBudgetResponse(status="available", unavailable_reason=None, limit=budget_limit_response(limit))


async def monthly_budget(current_user: AuthenticatedPrincipal) -> EvaluationMonthlyBudgetResponse:
    """The shared and user monthly limits the caller's provider calls are admitted against, as preflight fields."""
    try:
        headroom = await read_admission_headroom(
            get_async_session,
            runtime_authority(),
            funding=AttemptFundingEvidence(
                tenant_id=current_user.tenant_name,
                captured_at=datetime.now(timezone.utc),
                context=current_user.runtime_budget_context,
                user_id=current_user.user_id,
                principal_type=current_user.principal_kind,
            ),
        )
    except AuthorityUnavailable as exc:
        return EvaluationMonthlyBudgetResponse(
            budget_status="unavailable", budget_unavailable_reason=str(exc), shared_budget=None, user_budget=None
        )
    return EvaluationMonthlyBudgetResponse(
        budget_status="available",
        budget_unavailable_reason=None,
        shared_budget=budget_limit_response(headroom.funder),
        user_budget=budget_limit_response(headroom.user) if headroom.user is not None else None,
    )


async def bulk_action_preflight(
    run: Any,
    current_user: AuthenticatedPrincipal,
    *,
    kind: EvaluationBulkKind,
    count: int,
    judge: EvaluationModelConfig,
) -> EvaluationBulkActionPreflightResponse:
    """Read the run cap and the monthly limits a bulk request's provider calls are admitted against."""
    return EvaluationBulkActionPreflightResponse(
        kind=kind,
        count=count,
        judge=evaluation_judge_response(judge),
        projected_cost_usd=await EvaluationRunService.projected_bulk_cost(run, kind=kind, count=count),
        max_cost_usd=run.max_cost_usd,
        run_budget=await run_budget_response(run, current_user.tenant_name),
        **(await monthly_budget(current_user)).model_dump(),
    )
