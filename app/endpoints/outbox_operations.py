"""Tenant-bound service operations; no payload/credential inspection or authority override."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.authorization import authorize, machine_only_scope
from app.endpoints.principal_guards import require_scoped_machine_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.services.outbox_recovery import (
    OutboxRecoveryConflict,
    OutboxRecoveryNotFound,
    list_parked_outbox,
    retry_parked_outbox,
)

router = APIRouter(prefix="/internal/outbox", tags=["outbox-operations"])
OUTBOX_OPERATIONS_SCOPE = "agentflow:outbox:operate"


def _require_operator(principal: AuthenticatedPrincipal) -> None:
    if principal.principal_kind != "service":
        raise HTTPException(status_code=403, detail="Outbox operations require a machine principal.")
    require_scoped_machine_principal(
        principal,
        required_scope=OUTBOX_OPERATIONS_SCOPE,
        detail="Outbox operations require a scoped machine principal.",
    )


class ParkedOutboxEntry(BaseModel):
    id: UUID
    handler: str
    attempts: int
    created_at: datetime
    reason: Literal["retry_exhausted", "terminal"]
    max_attempts: int
    retry_allowed: bool


class ParkedOutboxList(BaseModel):
    entries: list[ParkedOutboxEntry]
    next_cursor: UUID | None


class RetryOutboxRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_attempts: StrictInt = Field(ge=0, le=2147483646)
    reason: StrictStr = Field(min_length=1, max_length=1000)


class RetryOutboxResponse(BaseModel):
    id: UUID
    status: Literal["queued"] = "queued"


@router.get("/parked", response_model=ParkedOutboxList)
async def inspect_parked_outbox(
    limit: int = Query(50, ge=1, le=100),
    after: UUID | None = Query(None),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> ParkedOutboxList:
    _require_operator(principal)
    return ParkedOutboxList(**await list_parked_outbox(limit=limit, after=after))


@router.post("/{entry_id}/retry", response_model=RetryOutboxResponse)
async def retry_outbox_entry(
    entry_id: UUID,
    request: RetryOutboxRequest,
    principal: AuthenticatedPrincipal = authorize(
        machine_only_scope(OUTBOX_OPERATIONS_SCOPE), principal=Depends(get_current_principal)
    ),
) -> RetryOutboxResponse:
    try:
        await retry_parked_outbox(
            entry_id,
            expected_attempts=request.expected_attempts,
            actor_id=principal.user_id,
            actor_kind=principal.principal_kind,
            reason=request.reason,
        )
    except OutboxRecoveryNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except OutboxRecoveryConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RetryOutboxResponse(id=entry_id)
