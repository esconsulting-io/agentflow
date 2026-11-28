"""Synchronous and asynchronous native decision operations for authenticated workflow clients."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Security

from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE, require_user_or_scoped_machine_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.context.tool_context import current_auth_principal
from framework.decisions.jobs import (
    DecisionConflict,
    cancel_decision_request,
    decision_job_id,
    decision_status,
    retry_decisions,
    submit_decisions,
)
from framework.decisions.models import DecisionResponse, DecisionRetry, DecisionSubmission

router = APIRouter(prefix="/llm/decisions", tags=["Decisions"])
Principal = Annotated[AuthenticatedPrincipal, Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE])]


async def _execution_principal(request: Request, principal: AuthenticatedPrincipal) -> AuthenticatedPrincipal:
    require_user_or_scoped_machine_principal(
        principal, required_scope=MACHINE_AGENT_CHAT_SCOPE, detail="Decision execution requires agent chat scope"
    )
    return await get_execution_principal(request, principal)


@router.post("", response_model=DecisionResponse)
async def evaluate_decisions(submission: DecisionSubmission, request: Request, current_user: Principal):
    principal = await _execution_principal(request, current_user)
    token = current_auth_principal.set(principal)
    try:
        return await submit_decisions(submission, principal)
    except DecisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, LookupError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        current_auth_principal.reset(token)


@router.get("/{job_id}", response_model=DecisionResponse)
async def get_decisions(job_id: UUID, request: Request, current_user: Principal):
    principal = await _execution_principal(request, current_user)
    try:
        return await decision_status(str(job_id), principal)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Decision operation not found") from exc


@router.get("/requests/{request_id}", response_model=DecisionResponse)
async def get_decision_request(request_id: UUID, request: Request, current_user: Principal):
    principal = await _execution_principal(request, current_user)
    try:
        return await decision_status(decision_job_id(str(request_id), principal), principal)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Decision operation not found") from exc


@router.post("/{job_id}/cancel", response_model=DecisionResponse)
async def cancel_decisions(job_id: UUID, request: Request, current_user: Principal):
    from framework.batch import job_store
    from framework.cancellation import cancel_call

    principal = await _execution_principal(request, current_user)
    try:
        operation = await decision_status(str(job_id), principal)
        if operation.status in {"queued", "processing"}:
            await cancel_call(f"batch_{job_id}", tenant=principal.tenant_name, user_id=principal.user_id)
            await job_store.mark_cancelled(str(job_id), "Decision operation cancelled by its owner")
        return await decision_status(str(job_id), principal)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Decision operation not found") from exc


@router.post("/{job_id}/retry", response_model=DecisionResponse)
async def retry_decision_items(job_id: UUID, retry: DecisionRetry, request: Request, current_user: Principal):
    principal = await _execution_principal(request, current_user)
    token = current_auth_principal.set(principal)
    try:
        return await retry_decisions(str(job_id), retry, principal)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Decision operation not found") from exc
    except DecisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        current_auth_principal.reset(token)


@router.post("/requests/{request_id}/cancel", response_model=DecisionResponse)
async def stop_decision_request(request_id: UUID, request: Request, current_user: Principal):
    principal = await _execution_principal(request, current_user)
    token = current_auth_principal.set(principal)
    try:
        return await cancel_decision_request(str(request_id), principal)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Decision operation not found") from exc
    finally:
        current_auth_principal.reset(token)
