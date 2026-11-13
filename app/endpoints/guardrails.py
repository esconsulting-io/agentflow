"""Guardrail API endpoints.

The catalog holds built-in definitions and workspace LLM guardrails, identified by stable slugs.
Tenant settings are updated through ``PATCH /guardrails/{guardrail_id}``.
Agent assignment (``/agents/{agent_id}/guardrails``) is built by ``agent_assignment_router``; each assignment is an
agent-owned instance whose settings the optional PUT body sets. Errors are ``ApiError`` bodies.

``available`` is the guardrail's one switch: an unavailable guardrail cannot be assigned and does not run for agents
that already hold it. Mandatory guardrails run regardless of ``available``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import ApiError, api_error_responses
from app.endpoints.agent_assignment_routes import AgentAssignmentSpec, agent_assignment_router
from app.endpoints.principal_guards import is_tenant_admin_principal
from app.endpoints.resource_models import CatalogResourceBase, ResourceAgentRef
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.agents.new_agent_template import new_agent_default_guardrail_ids
from framework.database.connection import get_database
from framework.guardrails.constants import GUARDRAIL_POLICY_MAX_LENGTH, GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH
from framework.guardrails.definition import GuardrailCadence
from framework.services.catalog_agent_associations import AgentRef, visible_agent_associations
from framework.services.tenant_config_service import (
    GuardrailInstanceSettings,
    GuardrailUnavailableError,
    agent_guardrail_instance_payload,
    assign_agent_guardrail,
    create_guardrail,
    get_guardrail_setting,
    get_guardrail_settings,
    list_guardrail_models,
    require_guardrail_catalog_row,
    set_guardrail_setting,
)

router = APIRouter(tags=["guardrails"])

_GUARDRAIL_ADMIN_MESSAGE = "Tenant admin permission required for guardrail changes."

CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]


def _guardrail_not_found(guardrail_id: str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        "guardrail_not_found",
        f"Guardrail '{guardrail_id}' not found.",
        {"guardrail_id": guardrail_id},
    )


# Slugs are exact strings; existence is checked after authorization, so an unknown slug is a 404.
GuardrailId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")]
GuardrailIdPath = Annotated[GuardrailId, Path(description="The guardrail id (its stable slug)")]
GuardrailStage = Literal["prompt", "response"]
GuardrailExecutionMode = Literal["blocking", "background"]
GuardrailEvaluatorType = Literal["llm", "deterministic"]
GuardrailCadenceCount = Annotated[int, Field(strict=True, ge=1, le=10000)]
GuardrailResponseViolationAction = Literal["correct", "replace"]

GuardrailPolicy = Annotated[str, Field(min_length=1, max_length=GUARDRAIL_POLICY_MAX_LENGTH, pattern=r"\S")]
GuardrailReplacementMessage = Annotated[
    str, Field(min_length=1, max_length=GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH, pattern=r"\S")
]
GuardrailModel = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S(.*\S)?$")]


class GuardrailSummary(CatalogResourceBase):
    """A built-in or workspace-authored guardrail with the tenant’s settings."""

    stage: GuardrailStage
    execution_mode: GuardrailExecutionMode
    evaluator_type: GuardrailEvaluatorType
    model: str | None = Field(description="The tenant's evaluator model; null for deterministic guardrails.")
    cadence: GuardrailCadence
    cadence_count: GuardrailCadenceCount = 1
    response_violation_action: GuardrailResponseViolationAction = "correct"
    mandatory: bool = Field(description="Mandatory guardrails run for every agent that holds them, available or not.")
    customized: bool = Field(description="Whether the tenant's settings differ from the shipped defaults.")


class GuardrailDetail(GuardrailSummary):
    """A guardrail with every tenant setting, its shipped defaults, and the editor contract."""

    policy: str | None
    default_policy: str | None
    replacement_message: str
    default_replacement_message: str
    default_model: str | None
    config: dict[str, JsonValue]
    default_config: dict[str, JsonValue]
    config_schema: dict[str, JsonValue]
    available_models: list[str] = Field(description="Models the tenant may choose; empty for deterministic guardrails.")


class GuardrailAssignment(BaseModel):
    """The agent-owned instance: a snapshot of the tenant settings taken at first assignment, then edited per agent."""

    instance_id: str
    policy: str | None
    replacement_message: str
    model: str | None
    config: dict[str, JsonValue]
    cadence: GuardrailCadence
    cadence_count: GuardrailCadenceCount = 1
    response_violation_action: GuardrailResponseViolationAction = "correct"
    customized: bool = Field(description="Whether the instance settings differ from the shipped defaults.")


_INSTANCE_FIELDS = (
    "instance_id",
    "policy",
    "replacement_message",
    "model",
    "config",
    "cadence",
    "cadence_count",
    "response_violation_action",
)


class AgentGuardrail(GuardrailSummary):
    """A guardrail assigned to the agent, with the agent's instance settings."""

    assignment: GuardrailAssignment


class GuardrailCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: Annotated[str, Field(min_length=1, max_length=255)]
    description: Annotated[str, Field(max_length=1024)] = ""
    stage: GuardrailStage
    execution_mode: GuardrailExecutionMode
    policy: GuardrailPolicy
    model: GuardrailModel
    replacement_message: GuardrailReplacementMessage
    cadence: GuardrailCadence = "every_turn"
    cadence_count: GuardrailCadenceCount = 1
    response_violation_action: GuardrailResponseViolationAction = "correct"


class GuardrailUpdateRequest(BaseModel):
    """Partial update of the tenant's settings. Omitted fields keep their values."""

    model_config = ConfigDict(extra="forbid")

    policy: GuardrailPolicy | None = None
    replacement_message: GuardrailReplacementMessage | None = None
    model: GuardrailModel | None = None
    config: dict[str, JsonValue] | None = None
    cadence: GuardrailCadence | None = None
    cadence_count: GuardrailCadenceCount = 1
    response_violation_action: GuardrailResponseViolationAction = "correct"
    available: StrictBool | None = None

    @model_validator(mode="after")
    def _require_a_change(self) -> GuardrailUpdateRequest:
        if not self.model_fields_set:
            raise ValueError("At least one guardrail field change must be provided")
        return self


class GuardrailAssignmentSettings(BaseModel):
    """The agent instance's settings; all fields are required. LLM guardrails need ``policy`` and ``model``,
    deterministic guardrails take null for both."""

    model_config = ConfigDict(extra="forbid")

    policy: GuardrailPolicy | None
    replacement_message: GuardrailReplacementMessage
    model: GuardrailModel | None
    config: dict[str, JsonValue]
    cadence: GuardrailCadence
    cadence_count: GuardrailCadenceCount = 1
    response_violation_action: GuardrailResponseViolationAction = "correct"


def _invalid(message: str) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, "guardrail_invalid", message)


async def _is_guardrail_admin(current_user: AuthenticatedPrincipal) -> bool:
    return await is_tenant_admin_principal(current_user, detail=_GUARDRAIL_ADMIN_MESSAGE)


async def _require_guardrail_admin(current_user: AuthenticatedPrincipal) -> None:
    """Tenant-admin write gate for tenant settings and agent assignments."""
    if not await _is_guardrail_admin(current_user):
        raise ApiError(status.HTTP_403_FORBIDDEN, "permission_denied", _GUARDRAIL_ADMIN_MESSAGE)


def _summary_values(setting: Mapping[str, Any], *, agents: list[AgentRef], editable: bool) -> dict[str, Any]:
    return {
        "id": setting["id"],
        "name": setting["label"],
        "description": setting["description"],
        "source": setting.get("source", "system"),
        "available": setting["available"],
        "editable": editable,
        "default_for_new_agent": setting["id"] in new_agent_default_guardrail_ids(),
        "agents": [ResourceAgentRef(id=agent.id, name=agent.name) for agent in agents],
        "created_at": setting["created_at"],
        "updated_at": setting["updated_at"],
        "stage": setting["stage"],
        "execution_mode": setting["execution_mode"],
        "evaluator_type": setting["evaluator_type"],
        "model": setting["model"],
        "cadence": setting["cadence"],
        "cadence_count": setting.get("cadence_count", 1),
        "response_violation_action": setting.get("response_violation_action", "correct"),
        "mandatory": setting["mandatory"],
        "customized": setting["is_custom"],
    }


def _detail(setting: Mapping[str, Any], *, agents: list[AgentRef], editable: bool) -> GuardrailDetail:
    return GuardrailDetail(
        **_summary_values(setting, agents=agents, editable=editable),
        policy=setting["policy"],
        default_policy=setting["default_policy"],
        replacement_message=setting["replacement_message"],
        default_replacement_message=setting["default_replacement_message"],
        default_model=setting["default_model"],
        config=setting["config"],
        default_config=setting["default_config"],
        config_schema=setting["config_schema"],
        available_models=setting["available_models"],
    )


async def _visible_agents(
    guardrail_ids: list[str], current_user: AuthenticatedPrincipal, *, session: AsyncSession | None = None
) -> dict[str, list[AgentRef]]:
    db = await get_database()
    return visible_agent_associations(
        await db.get_agent_refs_by_guardrail(guardrail_ids, session=session), principal=current_user
    )


async def _written_detail(guardrail_id: str, current_user: AuthenticatedPrincipal) -> GuardrailDetail:
    try:
        setting = await get_guardrail_setting(guardrail_id)
    except LookupError:
        raise _guardrail_not_found(guardrail_id) from None
    agents = (await _visible_agents([guardrail_id], current_user))[guardrail_id]
    return _detail(setting, agents=agents, editable=True)


@router.get(
    "/guardrails",
    summary="List guardrails",
    response_model=list[GuardrailSummary],
    responses=api_error_responses(403),
)
async def list_guardrails(
    current_user: CurrentUser,
    include_unavailable: Annotated[bool, Query(description="Include unavailable guardrails")] = False,
) -> list[GuardrailSummary]:
    db = await get_database()
    editable = await _is_guardrail_admin(current_user)
    async with db.async_session_factory() as session:
        settings = [
            setting
            for setting in await get_guardrail_settings(session=session)
            if include_unavailable or setting["available"]
        ]
        agents = await _visible_agents([str(setting["id"]) for setting in settings], current_user, session=session)
    return [
        GuardrailSummary(**_summary_values(setting, agents=agents[str(setting["id"])], editable=editable))
        for setting in settings
    ]


@router.get("/guardrails/models", summary="List models eligible for guardrail creation")
async def get_guardrail_models(current_user: CurrentUser) -> list[str]:
    await _require_guardrail_admin(current_user)
    return list(await list_guardrail_models())


@router.post(
    "/guardrails",
    summary="Create a workspace LLM guardrail",
    status_code=status.HTTP_201_CREATED,
    responses=api_error_responses(403, 422),
)
async def post_guardrail(request: GuardrailCreateRequest, current_user: CurrentUser) -> GuardrailDetail:
    await _require_guardrail_admin(current_user)
    try:
        setting = await create_guardrail(**request.model_dump(), updated_by=current_user.user_id)
    except ValueError as exc:
        raise _invalid(str(exc)) from None
    return _detail(setting, agents=[], editable=True)


@router.get(
    "/guardrails/{guardrail_id}",
    summary="Get a guardrail",
    response_model=GuardrailDetail,
    responses=api_error_responses(403, 404),
)
async def get_guardrail(guardrail_id: GuardrailIdPath, current_user: CurrentUser) -> GuardrailDetail:
    editable = await _is_guardrail_admin(current_user)
    try:
        setting = await get_guardrail_setting(guardrail_id)
    except LookupError:
        raise _guardrail_not_found(guardrail_id) from None
    agents = (await _visible_agents([guardrail_id], current_user))[guardrail_id]
    return _detail(setting, agents=agents, editable=editable)


@router.patch(
    "/guardrails/{guardrail_id}",
    summary="Update a guardrail's tenant settings",
    response_model=GuardrailDetail,
    responses=api_error_responses(403, 404, 422),
)
async def update_guardrail(
    request: GuardrailUpdateRequest, guardrail_id: GuardrailIdPath, current_user: CurrentUser
) -> GuardrailDetail:
    """Update the tenant's settings, including availability, in one write."""
    await _require_guardrail_admin(current_user)
    try:
        current = await get_guardrail_setting(guardrail_id)
    except LookupError:
        raise _guardrail_not_found(guardrail_id) from None
    changed = request.model_fields_set

    def merged(field: str, setting_key: str | None = None) -> Any:
        return getattr(request, field) if field in changed else current[setting_key or field]

    try:
        await set_guardrail_setting(
            guardrail_id,
            policy=merged("policy"),
            replacement_message=merged("replacement_message"),
            model=merged("model"),
            config=merged("config"),
            cadence=merged("cadence"),
            cadence_count=merged("cadence_count"),
            response_violation_action=merged("response_violation_action"),
            available=request.available,
            updated_by=current_user.user_id,
        )
    except ValueError as exc:
        raise _invalid(str(exc)) from None
    return await _written_detail(guardrail_id, current_user)


async def _authorize_assignment_read(_current_user: AuthenticatedPrincipal, _include_unavailable: bool) -> None:
    """Assigned guardrails are readable to every caller that may see the agent, unavailable ones included."""


async def _agent_guardrails(
    agent: AgentRef,
    current_user: AuthenticatedPrincipal,
    *,
    include_unavailable: bool,
    session: AsyncSession | None,
    only: str | None = None,
) -> list[AgentGuardrail]:
    db = await get_database()
    editable = await _is_guardrail_admin(current_user)
    settings = {str(setting["id"]): setting for setting in await get_guardrail_settings(session=session)}
    instances = [
        row
        for row in await db.list_agent_guardrail_instances(agent.id, session=session)
        if (only is None or row["guardrail_slug"] == only)
        and (include_unavailable or settings[row["guardrail_slug"]]["available"])
    ]
    slugs = [row["guardrail_slug"] for row in instances]
    agents = await _visible_agents(slugs, current_user, session=session)
    response = []
    for row in instances:
        setting = settings[row["guardrail_slug"]]
        instance = agent_guardrail_instance_payload(row, default_model=setting["default_model"])
        response.append(
            AgentGuardrail(
                **_summary_values(setting, agents=agents[row["guardrail_slug"]], editable=editable),
                assignment=GuardrailAssignment.model_validate(
                    {**{key: instance[key] for key in _INSTANCE_FIELDS}, "customized": instance["is_custom"]}
                ),
            )
        )
    return response


async def _list_agent_guardrails(
    agent: AgentRef, current_user: AuthenticatedPrincipal, include_unavailable: bool, session: AsyncSession
) -> list[AgentGuardrail]:
    return await _agent_guardrails(agent, current_user, include_unavailable=include_unavailable, session=session)


async def _assign_guardrail(
    agent: AgentRef,
    guardrail_id: str,
    current_user: AuthenticatedPrincipal,
    body: GuardrailAssignmentSettings | None,
) -> AgentGuardrail:
    settings = None
    if body is not None:
        settings = GuardrailInstanceSettings(
            policy=body.policy,
            replacement_message=body.replacement_message,
            model=body.model,
            config=dict(body.config),
            cadence=body.cadence,
            cadence_count=body.cadence_count if "cadence_count" in body.model_fields_set else None,
            response_violation_action=(
                body.response_violation_action if "response_violation_action" in body.model_fields_set else None
            ),
        )
    try:
        await assign_agent_guardrail(agent.id, guardrail_id, settings=settings, updated_by=current_user.user_id)
    except LookupError:
        raise _guardrail_not_found(guardrail_id) from None
    except GuardrailUnavailableError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, "guardrail_unavailable", str(exc)) from None
    except ValueError as exc:
        raise _invalid(str(exc)) from None
    [assigned] = await _agent_guardrails(agent, current_user, include_unavailable=True, session=None, only=guardrail_id)
    return assigned


async def _unassign_guardrail(agent: AgentRef, guardrail_id: str, _current_user: AuthenticatedPrincipal) -> None:
    try:
        await require_guardrail_catalog_row(guardrail_id)
    except LookupError:
        raise _guardrail_not_found(guardrail_id) from None
    await (await get_database()).unassign_guardrail(agent.id, guardrail_id)


router.include_router(
    agent_assignment_router(
        AgentAssignmentSpec(
            segment="guardrails",
            id_param="guardrail_id",
            id_type=GuardrailId,
            response_model=AgentGuardrail,
            authorize_read=_authorize_assignment_read,
            authorize_write=_require_guardrail_admin,
            list_assigned=_list_agent_guardrails,
            assign=_assign_guardrail,
            unassign=_unassign_guardrail,
            assign_body=GuardrailAssignmentSettings,
        )
    )
)
