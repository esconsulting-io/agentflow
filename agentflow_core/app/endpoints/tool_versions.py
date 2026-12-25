"""Compare and restore saved authored source: the tool's creator or a tenant admin, through the current tool writer."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import authorize, resource_author
from agentflow_core.app.endpoints import tools
from agentflow_core.database.connection import get_database
from agentflow_core.database.definition_versions import (
    list_definition_versions,
    read_definition_document,
    use_repeatable_read,
)
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tools.history import MAX_TOOL_DEFINITION_REVISION, ToolDefinitionDocument, tool_definition_document

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool

router = APIRouter(prefix="/tools", tags=["Tools"])
ToolVersionPath = Annotated[int, Path(ge=1, le=MAX_TOOL_DEFINITION_REVISION)]
_TOOL_AUTHOR = resource_author("tools:write", "tools:admin", "tools:*")


class ToolVersionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int
    superseded_at: datetime
    superseded_by_user_id: str | None


class RestoreToolVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1, le=MAX_TOOL_DEFINITION_REVISION)


async def _history_database(current_user: tools.AuthenticatedPrincipal) -> PostgreSQLSessionPool:
    await tools._require_tool_reader(current_user, include_unavailable=False)
    return await get_database()


async def _require_history_tool(
    session: DbSession, tool_id: UUID, current_user: tools.AuthenticatedPrincipal
) -> ToolData:
    tool = await tools._require_visible_tool(tool_id, current_user, session=session)
    tools._require_tool_change(current_user, tool)
    if not tools._is_editable_kind(tool):
        raise ApiError(
            409, ErrorCode.TOOL_NOT_EDITABLE, "Only authored custom tools have restorable definition history."
        )
    return tool


async def _read_version(session: DbSession, tool_id: UUID, revision: int) -> ToolDefinitionDocument:
    document = await read_definition_document(session, "tool", tool_id, revision)
    if document is None:
        raise ApiError(404, ErrorCode.TOOL_VERSION_NOT_FOUND, f"No stored definition for tool revision {revision}.")
    try:
        return ToolDefinitionDocument.model_validate(document)
    except ValidationError as exc:
        raise ApiError(409, ErrorCode.TOOL_VERSION_INVALID, "The retained tool definition is invalid.") from exc


@router.get(
    "/{tool_id}/versions", response_model=list[ToolVersionSummary], responses=api_error_responses(403, 404, 409)
)
async def list_tool_versions(
    tool_id: tools.ToolIdPath,
    current_user: tools.CurrentUser,
    before_revision: Annotated[int | None, Query(ge=1, le=MAX_TOOL_DEFINITION_REVISION)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> list[ToolVersionSummary]:
    db = await _history_database(current_user)
    async with db.async_session_factory() as session:
        await _require_history_tool(session, tool_id, current_user)
        rows = await list_definition_versions(session, "tool", tool_id, before_revision=before_revision, limit=limit)
        return [ToolVersionSummary.model_validate(row) for row in rows]


@router.get(
    "/{tool_id}/versions/{revision}",
    response_model=ToolDefinitionDocument,
    responses=api_error_responses(403, 404, 409),
)
async def get_tool_version(
    tool_id: tools.ToolIdPath, revision: ToolVersionPath, current_user: tools.CurrentUser
) -> ToolDefinitionDocument:
    db = await _history_database(current_user)
    async with db.async_session_factory() as session:
        await _require_history_tool(session, tool_id, current_user)
        return await _read_version(session, tool_id, revision)


class ToolDefinitionChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str
    current: JsonValue
    previous: JsonValue


class ToolVersionComparison(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_revision: int
    changes: list[ToolDefinitionChange]


@router.get(
    "/{tool_id}/versions/{revision}/comparison",
    response_model=ToolVersionComparison,
    responses=api_error_responses(403, 404, 409),
)
async def compare_tool_version(
    tool_id: tools.ToolIdPath, revision: ToolVersionPath, current_user: tools.CurrentUser
) -> ToolVersionComparison:
    db = await _history_database(current_user)
    async with db.async_session_factory() as session:
        await use_repeatable_read(session)
        tool = await _require_history_tool(session, tool_id, current_user)
        previous = (await _read_version(session, tool_id, revision)).model_dump(mode="json")
        current = tool_definition_document(tool).model_dump(mode="json")
    changes = []
    for field in ("name", "description", "function_code", "configuration", "provenance"):
        if field in {"configuration", "provenance"}:
            for key in sorted(current[field].keys() | previous[field].keys()):
                now, before = current[field].get(key), previous[field].get(key)
                if now != before:
                    changes.append(ToolDefinitionChange(field=f"{field}.{key}", current=now, previous=before))
        elif current[field] != previous[field]:
            changes.append(ToolDefinitionChange(field=field, current=current[field], previous=previous[field]))
    return ToolVersionComparison(current_revision=int(tool.metadata.get("version") or 1), changes=changes)


@router.post(
    "/{tool_id}/versions/{revision}/restore",
    response_model=tools.ToolDetail,
    responses=api_error_responses(403, 404, 409, 422, 503),
    dependencies=[authorize(_TOOL_AUTHOR, detail=tools._TOOL_AUTHOR_MESSAGE)],
)
async def restore_tool_version(
    tool_id: tools.ToolIdPath,
    revision: ToolVersionPath,
    request: RestoreToolVersionRequest,
    current_user: tools.CurrentUser,
) -> tools.ToolDetail:
    document = await get_tool_version(tool_id, revision, current_user)
    if document.configuration.get("sandbox_mode") != "sugarbun" or document.function_code is None:
        raise ApiError(
            409,
            ErrorCode.TOOL_VERSION_RUNTIME_UNSUPPORTED,
            "Migrate this historical runtime explicitly before restoring it.",
        )
    try:
        patch = tools.ToolUpdateRequest.model_validate(
            {
                **{key: value for key, value in document.configuration.items() if key != "sandbox_mode"},
                "description": document.description,
                "function_code": document.function_code,
                "expected_revision": request.expected_revision,
            }
        )
    except ValidationError as exc:
        raise ApiError(
            409,
            ErrorCode.TOOL_VERSION_RUNTIME_UNSUPPORTED,
            "The historical definition no longer satisfies current tool rules.",
        ) from exc
    return await tools._update_tool(
        patch, tool_id, current_user, restored_from_revision=revision, restored_definition=document
    )
