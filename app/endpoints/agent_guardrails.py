"""Per-agent guardrail assignment endpoints.

Exposes the ``agent_guardrails`` assignment instances: catalog guardrails
available for assignment, the agent-owned snapshots currently assigned, and
admin-gated attach/detach/edit. Assignment copies the catalog configuration
once; runtime plan resolution reads the active instance rows on every
conversation turn, so later catalog edits do not rewrite an agent.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import MessageResponse, _resolve_agent_db_id, get_agent_by_id
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import get_database
from framework.guardrails.constants import (
    GUARDRAIL_POLICY_MAX_LENGTH,
    GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH,
)
from framework.guardrails.definition import GuardrailCadence
from framework.services.agent_catalog_service import agent_metadata_read_session, get_active_agent_catalog_entry
from framework.services.tenant_config_service import (
    _agent_guardrail_setting_payload,
    _guardrail_setting_with_model_options,
    get_guardrail_settings,
    set_agent_guardrail_setting,
)

router = APIRouter(tags=["guardrails"])


class AgentGuardrail(BaseModel):
    """One guardrail catalog option or agent-owned guardrail instance."""

    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    description: str
    stage: Literal["prompt", "response"]
    execution_mode: Literal["blocking", "background"]
    evaluator_type: Literal["llm", "deterministic"]
    instance_id: str | None
    policy: str | None
    replacement_message: str
    model: str | None
    config: dict[str, Any]
    config_schema: dict[str, Any]
    available_models: list[str]
    # Deprecated wire-compatible alias; both fields use the tenant-resolved choices.
    allowed_models: list[str]
    cadence: Literal["every_turn", "first_message"]
    enabled: bool
    mandatory: bool = False
    available_in_catalog: bool
    assigned: bool
    is_custom: bool


class AgentGuardrailUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy: str | None = Field(..., max_length=GUARDRAIL_POLICY_MAX_LENGTH)
    replacement_message: str = Field(..., max_length=GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH)
    model: str | None = Field(..., min_length=1, max_length=128)
    config: dict[str, Any]
    cadence: GuardrailCadence


async def _require_guardrail_admin(current_user: AuthenticatedPrincipal) -> None:
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for guardrail assignment changes."
    )


async def _resolve_guardrail_row_or_404(db, guardrail_id: str) -> dict:
    row = await db.get_db_guardrail(slug=guardrail_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Guardrail '{guardrail_id}' not found")
    return row


def _agent_guardrail_response(
    setting: dict[str, object] | None,
    instance: dict[str, object] | None,
    *,
    available_models: tuple[str, ...],
) -> AgentGuardrail:
    if setting is None:
        if instance is None:
            raise ValueError("Guardrail response requires a catalog setting or instance")
        payload = _agent_guardrail_setting_payload(instance, available_in_catalog=False)
        payload["enabled"] = bool(instance.get("enabled", True))
    else:
        payload = {
            key: setting[key]
            for key in (
                "id",
                "label",
                "description",
                "stage",
                "execution_mode",
                "evaluator_type",
                "policy",
                "replacement_message",
                "model",
                "config",
                "config_schema",
                "cadence",
                "enabled",
                "mandatory",
                "available_in_catalog",
                "is_custom",
            )
        }
        if instance is None:
            payload.update(instance_id=None, assigned=False)
        else:
            payload.update(
                _agent_guardrail_setting_payload(
                    instance,
                    available_in_catalog=bool(setting["available_in_catalog"]),
                    default_model=setting.get("default_model"),
                ),
                instance_id=str(instance["instance_id"]),
            )
    payload = _guardrail_setting_with_model_options(payload, available_models)
    return AgentGuardrail.model_validate(payload)


@router.get("/agents/{id}/guardrails", summary="List Agent Guardrails")
async def get_agent_guardrails(
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> list[AgentGuardrail]:
    """The catalog plus any assigned instances that are no longer catalog-visible.

    Catalog rows are overlaid with the agent-owned snapshot when assigned, so
    the SPA can render available-vs-selected and edit the effective instance
    from a single call.
    """
    db = await get_database()
    async with agent_metadata_read_session(db, agent_id=id) as session:
        agent = await get_active_agent_catalog_entry(id, session=session)
        agent_db_id = _resolve_agent_db_id(agent, id)
        instance_rows = await db.list_agent_guardrail_instances(agent_db_id, session=session)
        catalog = await get_guardrail_settings(session=session)
    instances = {row["guardrail_slug"]: row for row in instance_rows}
    catalog_slugs = {setting["id"] for setting in catalog}
    available_models = next(
        (setting["available_models"] for setting in catalog if setting["evaluator_type"] == "llm"),
        [],
    )
    if not isinstance(available_models, list) or not all(isinstance(model, str) for model in available_models):
        raise ValueError("Guardrail catalog available_models must be a string array")
    model_choices = tuple(available_models)
    response = [
        _agent_guardrail_response(setting, instances.get(setting["id"]), available_models=model_choices)
        for setting in catalog
    ]
    response.extend(
        _agent_guardrail_response(None, instance, available_models=model_choices)
        for slug, instance in instances.items()
        if slug not in catalog_slugs
    )
    return response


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
    assigned = await db.assign_guardrail(agent_db_id, guardrail["id"], assigned_by=current_user.user_id)
    if not assigned:
        raise HTTPException(
            status_code=409,
            detail=f"Guardrail '{guardrail_id}' is unavailable in the catalog and cannot be assigned to an agent",
        )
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
    agent_db_id = _resolve_agent_db_id(agent, id)
    removed = await db.unassign_guardrail(agent_db_id, guardrail_id)
    if not removed:
        raise HTTPException(status_code=404, detail=f"Guardrail '{guardrail_id}' not assigned to agent '{id}'")
    return MessageResponse(message=f"Guardrail '{guardrail_id}' detached from agent '{id}'")


@router.patch(
    "/agents/{id}/guardrails/{guardrail_id}",
    summary="Update an Agent Guardrail Instance",
    response_model=AgentGuardrail,
)
async def update_agent_guardrail(
    request: AgentGuardrailUpdateRequest,
    id: str = Path(..., description="The agent ID"),
    guardrail_id: str = Path(..., min_length=1, max_length=64, description="Guardrail ID (slug)"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> AgentGuardrail:
    await _require_guardrail_admin(current_user)
    agent = await get_agent_by_id(id)
    agent_db_id = _resolve_agent_db_id(agent, id)
    try:
        setting = await set_agent_guardrail_setting(
            agent_db_id,
            guardrail_id,
            policy=request.policy,
            replacement_message=request.replacement_message,
            model=request.model,
            config=request.config,
            cadence=request.cadence,
            updated_by=current_user.user_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return AgentGuardrail.model_validate({**setting, "assigned": True})
