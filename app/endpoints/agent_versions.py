"""Compare and restore authored agent settings through the current configuration writer."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
from typing import Annotated, cast

from fastapi import APIRouter, Path, Query
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator

from app.api_errors import ApiError, api_error_responses
from app.authorization import TENANT_ADMIN, authorize
from app.endpoints import agents
from framework.database.agent_definition_history import (
    AGENT_DEFINITION_FIELDS,
    AGENT_NULLABLE_DEFINITION_FIELDS,
    AGENT_PRESENTATION_FIELDS,
)
from framework.database.connection import get_database
from framework.database.definition_versions import (
    AuthoredAgent,
    get_authored_agent,
    list_definition_versions,
    read_definition_document,
    use_repeatable_read,
)
from framework.database.session import DbSession
from framework.error_codes import ErrorCode

router = APIRouter(prefix="/agents", tags=["Agents"])
Revision = Annotated[int, Path(ge=1, le=2_147_483_647)]


class AgentDefinitionDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    definition: dict[str, JsonValue]
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def verify_source(self) -> AgentDefinitionDocument:
        if set(self.definition) != set(AGENT_DEFINITION_FIELDS) | set(AGENT_PRESENTATION_FIELDS):
            raise ValueError("Agent history must contain exactly the authored settings")
        encoded = json.dumps(self.definition, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if hashlib.sha256(encoded).hexdigest() != self.sha256:
            raise ValueError("Retained agent definition does not match its digest")
        return self


class AgentVersionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int
    superseded_at: datetime
    superseded_by_user_id: str | None


class AgentDefinitionChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str
    current: JsonValue
    previous: JsonValue


class AgentVersionComparison(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_revision: int
    changes: list[AgentDefinitionChange]


class RestoreAgentVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1, le=2_147_483_647)


async def _current(session: DbSession, agent_id: str, principal: agents.AuthenticatedPrincipal) -> AuthoredAgent:
    await agents.load_assignment_agent(agent_id, principal, session=session)
    row = await get_authored_agent(session, agent_id)
    if row is None or not row.is_active:
        raise agents._not_found(agent_id)
    if row.is_system_agent:
        raise ApiError(409, ErrorCode.AGENT_SYSTEM_READONLY, "Code-defined agents have no authored definition history.")
    return row


async def _read(session: DbSession, agent_id: str, revision: int) -> AgentDefinitionDocument:
    document = await read_definition_document(session, "agent", agent_id, revision)
    if document is None:
        raise ApiError(404, ErrorCode.AGENT_VERSION_NOT_FOUND, f"No stored agent definition for revision {revision}.")
    try:
        return AgentDefinitionDocument.model_validate(document)
    except ValidationError as exc:
        raise ApiError(409, ErrorCode.AGENT_VERSION_INVALID, "The retained agent definition is invalid.") from exc


@router.get(
    "/{agent_id}/versions", response_model=list[AgentVersionSummary], responses=api_error_responses(403, 404, 409)
)
async def list_agent_versions(
    agent_id: agents.AgentIdPath,
    current_user: agents.CurrentUser,
    before_revision: Annotated[int | None, Query(ge=1, le=2_147_483_647)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> list[AgentVersionSummary]:
    await agents._require_admin(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        await _current(session, agent_id, current_user)
        result = await list_definition_versions(
            session, "agent", agent_id, before_revision=before_revision, limit=limit
        )
        return [AgentVersionSummary.model_validate(row) for row in result]


@router.get(
    "/{agent_id}/versions/{revision}",
    response_model=AgentDefinitionDocument,
    responses=api_error_responses(403, 404, 409),
)
async def get_agent_version(
    agent_id: agents.AgentIdPath, revision: Revision, current_user: agents.CurrentUser
) -> AgentDefinitionDocument:
    await agents._require_admin(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        await _current(session, agent_id, current_user)
        return await _read(session, agent_id, revision)


@router.get(
    "/{agent_id}/versions/{revision}/comparison",
    response_model=AgentVersionComparison,
    responses=api_error_responses(403, 404, 409),
)
async def compare_agent_version(
    agent_id: agents.AgentIdPath, revision: Revision, current_user: agents.CurrentUser
) -> AgentVersionComparison:
    await agents._require_admin(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        await use_repeatable_read(session)
        row = await _current(session, agent_id, current_user)
        prior = (await _read(session, agent_id, revision)).definition
        current = row.definition()
        return AgentVersionComparison(
            current_revision=row.revision,
            changes=[
                AgentDefinitionChange(field=key, current=current[key], previous=prior[key])
                for key in current
                if current[key] != prior[key]
            ],
        )


@router.post(
    "/{agent_id}/versions/{revision}/restore",
    response_model=agents.AgentDetail,
    responses=api_error_responses(403, 404, 409, 422),
    dependencies=[authorize(TENANT_ADMIN, detail=agents._ADMIN_MESSAGE)],
)
async def restore_agent_version(
    agent_id: agents.AgentIdPath,
    revision: Revision,
    request: RestoreAgentVersionRequest,
    current_user: agents.CurrentUser,
) -> agents.AgentDetail:
    db = await get_database()
    async with db.async_session_factory() as session:
        await use_repeatable_read(session)
        row = await _current(session, agent_id, current_user)
        definition = (await _read(session, agent_id, revision)).definition
        current_llm_config = dict(cast(dict[str, JsonValue], row.llm_config))
    clear = frozenset(key for key in AGENT_NULLABLE_DEFINITION_FIELDS if definition[key] is None)
    values = {key: value for key, value in definition.items() if key not in clear}
    historical_llm = values.get("llm_config")
    if not isinstance(historical_llm, dict):
        raise ApiError(409, ErrorCode.AGENT_VERSION_INVALID, "The retained agent model settings are invalid.")
    # PATCH is a merge; explicit nulls remove settings absent from the retained definition.
    values["llm_config"] = {**dict.fromkeys(current_llm_config.keys() - historical_llm.keys()), **historical_llm}
    try:
        patch = agents.AgentUpdateRequest.model_validate({**values, "expected_revision": request.expected_revision})
    except ValidationError as exc:
        raise ApiError(
            409,
            ErrorCode.AGENT_VERSION_INCOMPATIBLE,
            "The historical definition no longer satisfies current agent rules.",
        ) from exc
    return await agents._update_agent(
        agent_id, patch, current_user, restored_from_revision=revision, clear_definition_fields=clear
    )
