"""Per-agent guardrail assignment endpoints.

Exposes the ``agent_guardrails`` junction between the ``guardrails`` catalog and
an agent: the catalog guardrails available for assignment, which are currently
assigned, and admin-gated attach/detach. Layout parallels the per-agent skill
routes in ``app/endpoints/skills.py`` (admin guard, catalog-availability check,
junction write). Runtime plan resolution reads the active junction rows on every
conversation turn, so assignment changes need no cache invalidation.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import MessageResponse, _resolve_agent_db_id, get_agent_by_id
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import get_database
from framework.services.tenant_config_service import get_guardrail_settings

router = APIRouter(tags=["guardrails"])


class AgentGuardrail(BaseModel):
    """One catalog guardrail as seen from a single agent's assignment view."""

    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    description: str
    stage: Literal["prompt", "response"]
    execution_mode: Literal["blocking", "background"]
    evaluator_type: Literal["llm", "deterministic"]
    cadence: Literal["every_turn", "first_message"]
    enabled: bool
    available_in_catalog: bool
    assigned: bool


async def _require_guardrail_admin(current_user: AuthenticatedPrincipal) -> None:
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for guardrail assignment changes."
    )


async def _resolve_guardrail_row_or_404(db, guardrail_id: str) -> dict:
    row = await db.get_db_guardrail(slug=guardrail_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Guardrail '{guardrail_id}' not found")
    return row


@router.get("/agents/{id}/guardrails", summary="List Agent Guardrails")
async def get_agent_guardrails(
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> list[AgentGuardrail]:
    """The full guardrail catalog annotated with this agent's assignment state.

    Returns every active catalog guardrail (mirroring the tenant settings list)
    with an ``assigned`` flag set from the agent's active ``agent_guardrails``
    rows, so the SPA can render available-vs-selected from a single call.
    """
    agent = await get_agent_by_id(id)
    db = await get_database()
    agent_db_id = _resolve_agent_db_id(agent, id)
    assigned_slugs = set(await db.list_assigned_agent_guardrail_slugs(agent_db_id))
    catalog = await get_guardrail_settings()
    return [
        AgentGuardrail.model_validate(
            {
                "id": setting["id"],
                "label": setting["label"],
                "description": setting["description"],
                "stage": setting["stage"],
                "execution_mode": setting["execution_mode"],
                "evaluator_type": setting["evaluator_type"],
                "cadence": setting["cadence"],
                "enabled": setting["enabled"],
                "available_in_catalog": setting["available_in_catalog"],
                "assigned": setting["id"] in assigned_slugs,
            }
        )
        for setting in catalog
    ]


@router.put(
    "/agents/{id}/guardrails/{guardrail_id}",
    summary="Assign Guardrail to Agent",
    response_model=MessageResponse,
)
async def assign_guardrail_to_agent(
    id: str = Path(..., description="The agent ID"),
    guardrail_id: str = Path(..., min_length=1, max_length=64, description="Guardrail ID (slug)"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> MessageResponse:
    await _require_guardrail_admin(current_user)
    agent = await get_agent_by_id(id)
    db = await get_database()
    guardrail = await _resolve_guardrail_row_or_404(db, guardrail_id)
    agent_db_id = _resolve_agent_db_id(agent, id)
    # Idempotent upsert: re-applying an already-active binding must succeed even
    # if the guardrail later became unavailable. Only block NEWLY assigning a
    # hidden guardrail — an existing active binding short-circuits the 409.
    already_active = guardrail["slug"] in set(await db.list_assigned_agent_guardrail_slugs(agent_db_id))
    if not already_active and not bool(guardrail["available_in_catalog"]):
        raise HTTPException(
            status_code=409,
            detail=f"Guardrail '{guardrail_id}' is unavailable in the catalog and cannot be assigned to an agent",
        )
    await db.assign_guardrail(agent_db_id, guardrail["id"])
    return MessageResponse(message=f"Guardrail '{guardrail_id}' assigned to agent '{id}'")


@router.delete(
    "/agents/{id}/guardrails/{guardrail_id}",
    summary="Detach Guardrail from Agent",
    response_model=MessageResponse,
)
async def detach_guardrail_from_agent(
    id: str = Path(..., description="The agent ID"),
    guardrail_id: str = Path(..., min_length=1, max_length=64, description="Guardrail ID (slug)"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> MessageResponse:
    await _require_guardrail_admin(current_user)
    agent = await get_agent_by_id(id)
    db = await get_database()
    guardrail = await _resolve_guardrail_row_or_404(db, guardrail_id)
    agent_db_id = _resolve_agent_db_id(agent, id)
    removed = await db.unassign_guardrail(agent_db_id, guardrail["id"])
    if not removed:
        raise HTTPException(status_code=404, detail=f"Guardrail '{guardrail_id}' not assigned to agent '{id}'")
    return MessageResponse(message=f"Guardrail '{guardrail_id}' detached from agent '{id}'")
