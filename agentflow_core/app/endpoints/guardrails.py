"""Guardrail API endpoints.

The catalog holds built-in definitions and workspace LLM guardrails, identified by stable slugs.
Tenant settings are updated through ``PATCH /guardrails/{guardrail_id}``.
``DELETE /guardrails/{guardrail_id}`` archives a workspace guardrail for a tenant admin or its creator; built-ins
cannot be deleted. Agent assignment (``/agents/{agent_id}/guardrails``) is built by ``agent_assignment_router``; each
assignment is an agent-owned instance whose settings the optional PUT body sets. Errors are ``ApiError`` bodies.

``available`` is the guardrail's one switch: an unavailable guardrail cannot be assigned and does not run for agents
that already hold it. New agents hold no guardrail unless their create request lists it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, model_validator

from agentflow_core.agent_catalog.access import visible_agent_associations
from agentflow_core.agents.resource_drafts import ResourceDraftCreation
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import AGENT_AUTHOR, RESOURCE_ACCESS, TENANT_ADMIN, authorize
from agentflow_core.app.endpoints.agent_assignment_routes import (
    AgentAssignmentSpec,
    agent_assignment_router,
    allow_assignment_read,
)
from agentflow_core.app.endpoints.principal_guards import is_tenant_admin_principal
from agentflow_core.app.endpoints.resource_models import CatalogResourceBase, ResourceAgentRef
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.catalog.guardrail_assignments import GuardrailAssignmentStore
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore, GuardrailInstanceRow
from agentflow_core.database.base import AgentRef
from agentflow_core.database.connection import get_database
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.guardrails.authoring import GuardrailCreateRequest
from agentflow_core.guardrails.catalog import (
    GuardrailBuiltInError,
    GuardrailDeleteForbiddenError,
    GuardrailEditorSetting,
    GuardrailInstanceSettings,
    GuardrailNotFoundError,
    GuardrailSetting,
    GuardrailUnavailableError,
    agent_guardrail_instance_payload,
    assign_agent_guardrail,
    create_guardrail,
    delete_guardrail,
    get_guardrail_setting,
    get_guardrail_settings,
    guardrail_delete_authorized,
    list_guardrail_models,
    require_guardrail_catalog_row,
    set_guardrail_setting,
)
from agentflow_core.guardrails.definition import GuardrailCadence, GuardrailViolationAction
from agentflow_core.guardrails.validation import (
    GuardrailCheckEveryNMessages,
    GuardrailInvalidError,
    GuardrailModelId,
    GuardrailPolicy,
    GuardrailReplacementMessage,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal

router = APIRouter(tags=["guardrails"])

_GUARDRAIL_ADMIN_MESSAGE = "Tenant admin permission required for guardrail changes."

CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]
GuardrailAdmin = Annotated[AuthenticatedPrincipal, authorize(TENANT_ADMIN, detail=_GUARDRAIL_ADMIN_MESSAGE)]
GUARDRAIL_ASSIGNMENT_WRITE_GATE = authorize(
    AGENT_AUTHOR, detail="A signed-in user is required to change an agent's guardrails."
)


def _guardrail_not_found(guardrail_id: str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        ErrorCode.GUARDRAIL_NOT_FOUND,
        f"Guardrail '{guardrail_id}' not found.",
        {"guardrail_id": guardrail_id},
    )


# Slugs are exact strings; existence is checked after authorization, so an unknown slug is a 404.
GuardrailId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")]
GuardrailIdPath = Annotated[GuardrailId, Path(description="The guardrail id (its stable slug)")]
GuardrailStage = Literal["prompt", "response"]
GuardrailExecutionMode = Literal["blocking", "background"]
GuardrailEvaluatorType = Literal["llm"]


class GuardrailSummary(CatalogResourceBase):
    """A built-in or workspace-authored guardrail with the tenant’s settings."""

    stage: GuardrailStage
    execution_mode: GuardrailExecutionMode
    evaluator_type: GuardrailEvaluatorType
    model: str | None = Field(description="The tenant's evaluator model.")
    catalog_unavailable_reason: Literal["not_initialized", "no_evaluator_model"] | None = Field(
        default=None, description="Why a known built-in has no initialized catalog row; null for persisted entries."
    )
    cadence: GuardrailCadence
    check_every_n_messages: int
    on_violation: GuardrailViolationAction
    customized: bool = Field(description="Whether the tenant's settings differ from the shipped defaults.")
    can_delete: bool = Field(
        description="Whether the caller may delete the guardrail: a workspace guardrail, and the caller is a tenant "
        "admin or the user who created it."
    )


class GuardrailDetail(GuardrailSummary):
    """A guardrail with every tenant setting, its shipped defaults, and the editor contract."""

    policy: str | None
    default_policy: str | None
    replacement_message: str
    default_replacement_message: str
    default_model: str | None
    config: dict[str, JsonValue]
    default_config: dict[str, JsonValue]
    default_cadence: GuardrailCadence
    default_check_every_n_messages: int
    default_on_violation: GuardrailViolationAction
    config_schema: dict[str, JsonValue]
    available_models: list[str] = Field(description="Models the tenant may choose.")


class GuardrailAssignment(BaseModel):
    """The agent-owned instance: a snapshot of the tenant settings taken when assigned, then edited per agent."""

    instance_id: str
    policy: str | None
    replacement_message: str
    model: str | None
    config: dict[str, JsonValue]
    cadence: GuardrailCadence
    check_every_n_messages: int
    on_violation: GuardrailViolationAction
    customized: bool = Field(description="Whether the instance settings differ from the shipped defaults.")


_INSTANCE_FIELDS = (
    "instance_id",
    "policy",
    "replacement_message",
    "model",
    "config",
    "cadence",
    "check_every_n_messages",
    "on_violation",
    "customized",
)


class AgentGuardrail(GuardrailSummary):
    """A guardrail assigned to the agent, with the agent's instance settings."""

    assignment: GuardrailAssignment


class GuardrailUpdateRequest(BaseModel):
    """Partial update of the tenant's settings. Omitted fields keep their values."""

    model_config = ConfigDict(extra="forbid")

    policy: GuardrailPolicy | None = None
    replacement_message: GuardrailReplacementMessage | None = None
    model: GuardrailModelId | None = None
    config: dict[str, JsonValue] | None = None
    cadence: GuardrailCadence | None = None
    check_every_n_messages: GuardrailCheckEveryNMessages | None = None
    on_violation: GuardrailViolationAction | None = None
    available: StrictBool | None = None

    @model_validator(mode="after")
    def _require_a_change(self) -> GuardrailUpdateRequest:
        if not self.model_fields_set:
            raise ValueError("At least one guardrail field change must be provided")
        return self


class GuardrailAssignmentSettings(BaseModel):
    """The agent instance's settings; all fields are required, and ``policy`` and ``model`` must be set."""

    model_config = ConfigDict(extra="forbid")

    policy: GuardrailPolicy | None
    replacement_message: GuardrailReplacementMessage
    model: GuardrailModelId | None
    config: dict[str, JsonValue]
    cadence: GuardrailCadence
    check_every_n_messages: GuardrailCheckEveryNMessages
    on_violation: GuardrailViolationAction


def _invalid(message: str) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.GUARDRAIL_INVALID, message)


async def _is_guardrail_admin(current_user: AuthenticatedPrincipal) -> bool:
    return await is_tenant_admin_principal(current_user, detail=_GUARDRAIL_ADMIN_MESSAGE)


async def _require_guardrail_admin(current_user: AuthenticatedPrincipal) -> None:
    """Tenant-admin write gate for tenant settings and agent assignments."""
    if not await _is_guardrail_admin(current_user):
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.GUARDRAIL_ADMIN_REQUIRED, _GUARDRAIL_ADMIN_MESSAGE)


@dataclass(frozen=True, slots=True)
class _Caller:
    """The caller's identity and tenant-admin standing, resolved once per request."""

    user_id: str
    is_admin: bool

    def can_delete(self, setting: GuardrailSetting) -> bool:
        return setting["source"] == "custom" and guardrail_delete_authorized(
            setting["created_by_user_id"], user_id=self.user_id, is_tenant_admin=self.is_admin
        )


async def _caller(current_user: AuthenticatedPrincipal) -> _Caller:
    return _Caller(user_id=current_user.user_id, is_admin=await _is_guardrail_admin(current_user))


def _summary_values(setting: GuardrailSetting, *, agents: list[AgentRef], caller: _Caller) -> dict[str, Any]:
    return {
        "id": setting["id"],
        "name": setting["label"],
        "description": setting["description"],
        "source": setting["source"],
        "available": setting["available"],
        "editable": caller.is_admin and setting.get("catalog_unavailable_reason") is None,
        "default_for_new_agent": False,
        "agents": [ResourceAgentRef(id=agent.id, name=agent.name) for agent in agents],
        "created_at": setting["created_at"],
        "updated_at": setting["updated_at"],
        "stage": setting["stage"],
        "execution_mode": setting["execution_mode"],
        "evaluator_type": setting["evaluator_type"],
        "model": setting["model"],
        "cadence": setting["cadence"],
        "check_every_n_messages": setting["check_every_n_messages"],
        "on_violation": setting["on_violation"],
        "customized": setting["customized"],
        "catalog_unavailable_reason": setting.get("catalog_unavailable_reason"),
        "can_delete": caller.can_delete(setting),
    }


def _detail(setting: GuardrailEditorSetting, *, agents: list[AgentRef], caller: _Caller) -> GuardrailDetail:
    return GuardrailDetail(
        **_summary_values(setting, agents=agents, caller=caller),
        policy=setting["policy"],
        default_policy=setting["default_policy"],
        replacement_message=setting["replacement_message"],
        default_replacement_message=setting["default_replacement_message"],
        default_model=setting["default_model"],
        config=setting["config"],
        default_config=setting["default_config"],
        default_cadence=setting["default_cadence"],
        default_check_every_n_messages=setting["default_check_every_n_messages"],
        default_on_violation=setting["default_on_violation"],
        config_schema=setting["config_schema"],
        available_models=setting["available_models"],
    )


async def _visible_agents(
    guardrail_ids: list[str], current_user: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> dict[str, list[AgentRef]]:
    db = await get_database()
    return visible_agent_associations(
        await AgentAssignmentStore(db).get_agent_refs_by_guardrail(guardrail_ids, session=session),
        principal=current_user,
    )


async def _guardrail_detail(guardrail_id: str, current_user: AuthenticatedPrincipal) -> GuardrailDetail:
    caller = await _caller(current_user)
    try:
        setting = await get_guardrail_setting(guardrail_id)
    except GuardrailNotFoundError:
        raise _guardrail_not_found(guardrail_id) from None
    agents = (await _visible_agents([guardrail_id], current_user))[guardrail_id]
    return _detail(setting, agents=agents, caller=caller)


# Guardrails are built-ins plus workspace guardrails; the cap bounds the response, not today's catalogs.
GUARDRAIL_LIST_LIMIT = 200
# Models the tenant may choose for an LLM guardrail (a model catalog).
GUARDRAIL_MODEL_LIST_LIMIT = 500


@router.get(
    "/guardrails",
    summary="List guardrails",
    response_model=list[GuardrailSummary],
    responses=api_error_responses(403),
)
async def list_guardrails(
    current_user: CurrentUser,
    include_unavailable: Annotated[bool, Query(description="Include unavailable guardrails")] = False,
    limit: Annotated[
        int, Query(ge=1, le=GUARDRAIL_LIST_LIMIT, description="Most guardrails to return, built-ins first")
    ] = GUARDRAIL_LIST_LIMIT,
) -> list[GuardrailSummary]:
    db = await get_database()
    caller = await _caller(current_user)
    async with db.async_session_factory() as session:
        # Built-ins merge with workspace rows in code order, so the cap applies to the merged catalog.
        settings = [
            setting
            for setting in await get_guardrail_settings(session=session)
            if include_unavailable or setting["available"]
        ][:limit]
        agents = await _visible_agents([str(setting["id"]) for setting in settings], current_user, session=session)
    return [
        GuardrailSummary(**_summary_values(setting, agents=agents[str(setting["id"])], caller=caller))
        for setting in settings
    ]


# Declared before ``/guardrails/{guardrail_id}``; no guardrail slug may be ``models`` (custom slugs are
# ``custom_<hex>``, and the endpoint contract test checks the built-in slugs).
@router.get(
    "/guardrails/models",
    summary="List models eligible for guardrail creation",
    response_model=list[str],
    responses=api_error_responses(403),
)
async def get_guardrail_models(
    current_user: CurrentUser,
    limit: Annotated[
        int, Query(ge=1, le=GUARDRAIL_MODEL_LIST_LIMIT, description="Most model ids to return")
    ] = GUARDRAIL_MODEL_LIST_LIMIT,
) -> list[str]:
    await _require_guardrail_admin(current_user)
    return list(await list_guardrail_models())[:limit]


@router.post(
    "/guardrails",
    summary="Create a workspace LLM guardrail",
    status_code=status.HTTP_201_CREATED,
    response_model=GuardrailDetail,
    responses=api_error_responses(403, 422),
)
async def post_guardrail(request: GuardrailCreateRequest, current_user: GuardrailAdmin) -> GuardrailDetail:
    return await _create_guardrail(request, current_user)


async def _create_guardrail(
    request: GuardrailCreateRequest,
    current_user: AuthenticatedPrincipal,
    *,
    draft_creation: ResourceDraftCreation | None = None,
) -> GuardrailDetail:
    await _require_guardrail_admin(current_user)
    try:
        setting = await create_guardrail(
            **request.model_dump(), created_by=current_user.user_id, draft_creation=draft_creation
        )
    except GuardrailInvalidError as exc:
        raise _invalid(str(exc)) from None
    return _detail(setting, agents=[], caller=_Caller(user_id=current_user.user_id, is_admin=True))


@router.get(
    "/guardrails/{guardrail_id}",
    summary="Get a guardrail",
    response_model=GuardrailDetail,
    responses=api_error_responses(403, 404),
)
async def get_guardrail(guardrail_id: GuardrailIdPath, current_user: CurrentUser) -> GuardrailDetail:
    return await _guardrail_detail(guardrail_id, current_user)


@router.patch(
    "/guardrails/{guardrail_id}",
    summary="Update a guardrail's tenant settings",
    response_model=GuardrailDetail,
    responses=api_error_responses(403, 404, 409, 422),
)
async def update_guardrail(
    request: GuardrailUpdateRequest, guardrail_id: GuardrailIdPath, current_user: GuardrailAdmin
) -> GuardrailDetail:
    """Update the tenant's settings, including availability, in one write."""
    try:
        current = await get_guardrail_setting(guardrail_id)
    except GuardrailNotFoundError:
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
            check_every_n_messages=merged("check_every_n_messages"),
            on_violation=merged("on_violation"),
            available=request.available,
            updated_by=current_user.user_id,
        )
    except GuardrailNotFoundError:
        raise _guardrail_not_found(guardrail_id) from None
    except GuardrailUnavailableError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.GUARDRAIL_UNAVAILABLE, str(exc)) from None
    except GuardrailInvalidError as exc:
        raise _invalid(str(exc)) from None
    return await _guardrail_detail(guardrail_id, current_user)


@router.delete(
    "/guardrails/{guardrail_id}",
    summary="Delete a workspace guardrail",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(403, 404, 409),
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def remove_guardrail(guardrail_id: GuardrailIdPath, current_user: CurrentUser) -> Response:
    """Archive a workspace guardrail and deactivate every agent instance of it.

    Allowed for a tenant admin or the user who created the guardrail. Built-in guardrails return 409. Saved run
    metadata keeps the slug, so past reviews still name the guardrail.
    """
    try:
        await delete_guardrail(
            guardrail_id,
            deleted_by=current_user.user_id,
            is_tenant_admin=await _is_guardrail_admin(current_user),
        )
    except GuardrailNotFoundError:
        raise _guardrail_not_found(guardrail_id) from None
    except GuardrailDeleteForbiddenError as exc:
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.GUARDRAIL_DELETE_DENIED, str(exc)) from None
    except GuardrailBuiltInError as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT, ErrorCode.GUARDRAIL_BUILT_IN, str(exc), {"guardrail_id": guardrail_id}
        ) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _agent_guardrail(
    setting: GuardrailSetting, row: GuardrailInstanceRow, *, agents: list[AgentRef], caller: _Caller
) -> AgentGuardrail:
    instance = agent_guardrail_instance_payload(row, setting)
    return AgentGuardrail(
        **_summary_values(setting, agents=agents, caller=caller),
        assignment=GuardrailAssignment.model_validate({key: instance[key] for key in _INSTANCE_FIELDS}),
    )


async def _list_agent_guardrails(
    agent: AgentRef, current_user: AuthenticatedPrincipal, include_unavailable: bool, session: DbSession
) -> list[AgentGuardrail]:
    db = await get_database()
    caller = await _caller(current_user)
    settings = {str(setting["id"]): setting for setting in await get_guardrail_settings(session=session)}
    instances = [
        row
        for row in await AgentAssignmentStore(db).list_agent_guardrail_instances(agent.id, session=session)
        if include_unavailable or settings[row["slug"]]["available"]
    ]
    agents = await _visible_agents([row["slug"] for row in instances], current_user, session=session)
    return [
        _agent_guardrail(settings[row["slug"]], row, agents=agents[row["slug"]], caller=caller) for row in instances
    ]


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
            check_every_n_messages=body.check_every_n_messages,
            on_violation=body.on_violation,
        )
    try:
        await assign_agent_guardrail(agent.id, guardrail_id, settings=settings, updated_by=current_user.user_id)
        setting = await get_guardrail_setting(guardrail_id)
    except GuardrailNotFoundError:
        raise _guardrail_not_found(guardrail_id) from None
    except GuardrailUnavailableError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.GUARDRAIL_UNAVAILABLE, str(exc)) from None
    except GuardrailInvalidError as exc:
        raise _invalid(str(exc)) from None
    row = await AgentAssignmentStore(await get_database()).get_agent_guardrail_instance(agent.id, guardrail_id)
    if row is None:
        raise RuntimeError(f"Guardrail '{guardrail_id}' instance for agent '{agent.id}' was not written")
    agents = (await _visible_agents([guardrail_id], current_user))[guardrail_id]
    return _agent_guardrail(setting, row, agents=agents, caller=await _caller(current_user))


async def _unassign_guardrail(agent: AgentRef, guardrail_id: str, _current_user: AuthenticatedPrincipal) -> None:
    try:
        await require_guardrail_catalog_row(guardrail_id)
    except GuardrailNotFoundError:
        raise _guardrail_not_found(guardrail_id) from None
    except GuardrailUnavailableError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.GUARDRAIL_UNAVAILABLE, str(exc)) from None
    await GuardrailAssignmentStore(await get_database()).unassign_guardrail(agent.id, guardrail_id)


router.include_router(
    agent_assignment_router(
        AgentAssignmentSpec(
            segment="guardrails",
            id_param="guardrail_id",
            id_type=GuardrailId,
            response_model=AgentGuardrail,
            authorize_read=allow_assignment_read,
            write_policy=GUARDRAIL_ASSIGNMENT_WRITE_GATE,
            list_assigned=_list_agent_guardrails,
            assign=_assign_guardrail,
            unassign=_unassign_guardrail,
            assign_body=GuardrailAssignmentSettings,
        )
    )
)
