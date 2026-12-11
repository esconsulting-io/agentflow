"""Review and explicitly roll back a source update, restoring its settings, prompts and resource assignments."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.json_schema import SkipJsonSchema

from app.api_errors import ApiError
from app.authorization import HUMAN_USER, TENANT_ADMIN, authorize
from app.endpoints.agent_assignment_routes import load_assignment_agent
from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.principal_guards import require_tenant_admin_principal, require_user_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.agents.configuration_errors import AgentConfigurationConflict
from framework.error_codes import ErrorCode
from framework.models.agent_lab_source_change import (
    AgentLabSourceChangeReceipt,
    RetainedAssignmentRows,
    RetainedSourceConfiguration,
)
from framework.services.agent_lab_source_changes import (
    SourceChangeConflict,
    can_rollback_source_change,
    get_source_change,
    rollback_source_change,
    source_change_receipt,
)
from framework.services.evaluation_config_integrity import EvaluationConfigurationConflict, capture_configuration

router = APIRouter(prefix="/agents", tags=["Agent Lab source changes"])
CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_principal)]


class ReviewedSourceConfiguration(RetainedSourceConfiguration):
    """A retained configuration as a reviewer sees it; per-assignment provenance and tool configuration stay private."""

    assignment_rows: SkipJsonSchema[RetainedAssignmentRows | None] = Field(default=None, exclude=True)


class SourceChangeComparison(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt: AgentLabSourceChangeReceipt
    current_revision: int
    current_fingerprint: str
    can_rollback: bool
    before: ReviewedSourceConfiguration
    after: ReviewedSourceConfiguration


class RollbackSourceChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    expected_revision: int = Field(strict=True, ge=1)
    expected_fingerprint: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="Accepted for clients that send it and not checked; the revision and retained state decide.",
    )


async def _require(agent_id: str, current_user: AuthenticatedPrincipal):
    require_user_principal(current_user, detail="Source changes require an explicit user review")
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required to review source changes"
    )
    return await load_assignment_agent(agent_id, current_user)


@router.get("/{agent_id}/lab-source-changes/{change_id}", response_model=SourceChangeComparison)
async def compare_source_change(agent_id: str, change_id: str, current_user: CurrentUser) -> SourceChangeComparison:
    await _require(agent_id, current_user)
    try:
        row: Any = await get_source_change(agent_id, change_id, current_user)
    except PermissionError as exc:
        raise ApiError(403, ErrorCode.AGENT_LAB_SOURCE_CHANGE_FORBIDDEN, str(exc)) from exc
    if row is None:
        raise ApiError(404, ErrorCode.AGENT_LAB_SOURCE_CHANGE_NOT_FOUND, "Source change not found")
    current = await capture_configuration(agent_id, current_user.user_id)
    current_revision = next(agent["revision"] for agent in current.definition["agents"] if agent["id"] == agent_id)
    try:
        return SourceChangeComparison(
            receipt=source_change_receipt(row),
            current_revision=current_revision,
            current_fingerprint=current.fingerprint,
            can_rollback=await can_rollback_source_change(row, current_user),
            before=ReviewedSourceConfiguration.model_validate(row.before_configuration),
            after=ReviewedSourceConfiguration.model_validate(row.after_configuration),
        )
    except ValidationError as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_SOURCE_CHANGE_INVALID, "The retained source change is invalid") from exc


@router.post(
    "/{agent_id}/lab-source-changes/{change_id}/rollback",
    response_model=AgentLabSourceChangeReceipt,
    dependencies=[
        authorize(
            HUMAN_USER,
            detail="Source changes require an explicit user review",
            principal=Depends(get_current_principal),
        ),
        authorize(
            TENANT_ADMIN,
            detail="Tenant admin permission required to review source changes",
            principal=Depends(get_current_principal),
        ),
    ],
)
async def rollback_source_change_endpoint(
    agent_id: str, change_id: str, body: RollbackSourceChangeRequest, request: Request, current_user: CurrentUser
) -> AgentLabSourceChangeReceipt:
    principal = await get_execution_principal(request, current_user)
    return await roll_back_change(
        agent_id, change_id, request_id=body.request_id, expected_revision=body.expected_revision, principal=principal
    )


async def roll_back_change(
    agent_id: str, change_id: str, *, request_id: UUID, expected_revision: int, principal: AuthenticatedPrincipal
) -> AgentLabSourceChangeReceipt:
    """Roll back a source change of an agent ``principal`` may see; failures carry the route's status and code."""
    await load_assignment_agent(agent_id, principal)
    try:
        return await rollback_source_change(
            agent_id=agent_id,
            change_id=change_id,
            request_id=request_id,
            expected_revision=expected_revision,
            principal=principal,
        )
    except PermissionError as exc:
        raise ApiError(403, ErrorCode.AGENT_LAB_SOURCE_CHANGE_FORBIDDEN, str(exc)) from exc
    except (SourceChangeConflict, EvaluationConfigurationConflict, AgentConfigurationConflict) as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_SOURCE_CHANGE_CONFLICT, str(exc)) from exc
    except ValidationError as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_SOURCE_CHANGE_INVALID, "The retained source change is invalid") from exc
