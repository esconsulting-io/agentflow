"""Synchronous and asynchronous native decision operations for authenticated workflow clients."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Request, Security

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import authorize, user_or_machine_scope
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.app.middleware.tracing_middleware import REQUEST_RECEIVED_AT_SCOPE_KEY
from agentflow_core.batch import job_cancellation
from agentflow_core.cancellation import cancel_call
from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.decisions.jobs import (
    DecisionConflict,
    cancel_decision_request,
    decision_job_id,
    decision_status,
    process_decision_job,
    retry_decisions,
    submit_decisions,
)
from agentflow_core.decisions.models import DecisionResponse, DecisionRetry, DecisionSubmission
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.workers.batch_capacity import get_batch_job_background_capacity

router = APIRouter(prefix="/llm/decisions", tags=["Decisions"])
Principal = Annotated[
    AuthenticatedPrincipal,
    authorize(
        user_or_machine_scope(MACHINE_AGENT_CHAT_SCOPE),
        detail="Decision execution requires agent chat scope",
        principal=Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE]),
    ),
]


def _start_queued_decision(job_id: str, payload: dict, principal: AuthenticatedPrincipal) -> None:
    """Start a committed callback job if a slot is free. The normal worker can win the same database claim."""
    capacity = get_batch_job_background_capacity()
    # A one-shot submission must neither displace nor join the polling workers' fair queue.
    if capacity.waiting_tenant_count or capacity.active_count >= capacity.limit:
        return
    lease = capacity.try_acquire(tenant=principal.tenant_name, operation="decision")
    if lease is None:
        return
    runner = process_decision_job(job_id, payload, principal.tenant_name, principal.user_id)
    try:
        task = fire_and_forget(runner, description=f"decision[{job_id}]")
    except BaseException:
        runner.close()
        lease.release()
        raise
    task.add_done_callback(lambda _: lease.release())


@router.post("", response_model=DecisionResponse)
async def evaluate_decisions(submission: DecisionSubmission, request: Request, current_user: Principal):
    principal = await get_execution_principal(request, current_user)
    token = current_auth_principal.set(principal)
    try:
        return await submit_decisions(
            submission,
            principal,
            start_queued=_start_queued_decision,
            request_started_at=request.scope.get(REQUEST_RECEIVED_AT_SCOPE_KEY),
        )
    except DecisionConflict as exc:
        raise ApiError(409, ErrorCode.DECISION_CONFLICT, str(exc)) from exc
    except (ValueError, LookupError) as exc:
        raise ApiError(422, ErrorCode.DECISION_INVALID, str(exc)) from exc
    finally:
        current_auth_principal.reset(token)


@router.get("/{job_id}", response_model=DecisionResponse)
async def get_decisions(job_id: UUID, request: Request, current_user: Principal):
    principal = await get_execution_principal(request, current_user)
    try:
        return await decision_status(str(job_id), principal)
    except LookupError as exc:
        raise ApiError(404, ErrorCode.DECISION_NOT_FOUND, "Decision operation not found") from exc


@router.get("/requests/{request_id}", response_model=DecisionResponse)
async def get_decision_request(request_id: UUID, request: Request, current_user: Principal):
    principal = await get_execution_principal(request, current_user)
    try:
        return await decision_status(decision_job_id(str(request_id), principal), principal)
    except LookupError as exc:
        raise ApiError(404, ErrorCode.DECISION_NOT_FOUND, "Decision operation not found") from exc


@router.post("/{job_id}/cancel", response_model=DecisionResponse)
async def cancel_decisions(job_id: UUID, request: Request, current_user: Principal):
    principal = await get_execution_principal(request, current_user)
    try:
        operation = await decision_status(str(job_id), principal)
        if operation.status in {"queued", "processing"}:
            await cancel_call(f"batch_{job_id}", tenant=principal.tenant_name, user_id=principal.user_id)
            await job_cancellation.mark_cancelled(str(job_id), "Decision operation cancelled by its owner")
        return await decision_status(str(job_id), principal)
    except LookupError as exc:
        raise ApiError(404, ErrorCode.DECISION_NOT_FOUND, "Decision operation not found") from exc


@router.post("/{job_id}/retry", response_model=DecisionResponse)
async def retry_decision_items(job_id: UUID, retry: DecisionRetry, request: Request, current_user: Principal):
    principal = await get_execution_principal(request, current_user)
    token = current_auth_principal.set(principal)
    try:
        return await retry_decisions(str(job_id), retry, principal, start_queued=_start_queued_decision)
    except LookupError as exc:
        raise ApiError(404, ErrorCode.DECISION_NOT_FOUND, "Decision operation not found") from exc
    except DecisionConflict as exc:
        raise ApiError(409, ErrorCode.DECISION_RETRY_CONFLICT, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(422, ErrorCode.DECISION_RETRY_INVALID, str(exc)) from exc
    finally:
        current_auth_principal.reset(token)


@router.post("/requests/{request_id}/cancel", response_model=DecisionResponse)
async def stop_decision_request(request_id: UUID, request: Request, current_user: Principal):
    principal = await get_execution_principal(request, current_user)
    token = current_auth_principal.set(principal)
    try:
        return await cancel_decision_request(str(request_id), principal)
    except LookupError as exc:
        raise ApiError(404, ErrorCode.DECISION_NOT_FOUND, "Decision operation not found") from exc
    finally:
        current_auth_principal.reset(token)
