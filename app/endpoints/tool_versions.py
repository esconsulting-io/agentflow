"""Compare and restore saved authored source through the current tool writer."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import ApiError, api_error_responses
from app.authorization import authorize, resource_writer
from app.endpoints import tools
from framework.database.connection import get_database
from framework.database.migration_models import ToolDefinitionVersion
from framework.services.tool_service import ToolData
from framework.tools.history import MAX_TOOL_DEFINITION_REVISION, ToolDefinitionDocument, tool_definition_document

if TYPE_CHECKING:
    from framework.database.postgresql import PostgreSQLDatabase

router = APIRouter(prefix="/tools", tags=["Tools"])
ToolVersionPath = Annotated[int, Path(ge=1, le=MAX_TOOL_DEFINITION_REVISION)]
_TOOL_WRITER = resource_writer("tools:write", "tools:admin", "tools:*")


class ToolVersionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int
    superseded_at: datetime
    superseded_by_user_id: str | None


class RestoreToolVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1, le=MAX_TOOL_DEFINITION_REVISION)


async def _history_database(current_user: tools.AuthenticatedPrincipal) -> PostgreSQLDatabase:
    await tools._require_tool_write(current_user)
    return await get_database()


async def _require_history_tool(session: AsyncSession, tool_id: UUID) -> ToolData:
    tool = await tools._require_tool(tool_id, session=session)
    if not tools._is_editable_kind(tool):
        raise ApiError(409, "tool_not_editable", "Only authored custom tools have restorable definition history.")
    return tool


async def _read_version(session: AsyncSession, tool_id: UUID, revision: int) -> ToolDefinitionDocument:
    document = await session.scalar(
        select(ToolDefinitionVersion.document).where(
            ToolDefinitionVersion.tool_id == tool_id,
            ToolDefinitionVersion.revision == revision,
        )
    )
    if document is None:
        raise ApiError(404, "tool_version_not_found", f"No stored definition for tool revision {revision}.")
    try:
        return ToolDefinitionDocument.model_validate(document)
    except ValidationError as exc:
        raise ApiError(409, "tool_version_invalid", "The retained tool definition is invalid.") from exc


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
        await _require_history_tool(session, tool_id)
        version = ToolDefinitionVersion
        query = select(version.revision, version.superseded_at, version.superseded_by_user_id).where(
            version.tool_id == tool_id
        )
        if before_revision is not None:
            query = query.where(version.revision < before_revision)
        rows = await session.execute(query.order_by(version.revision.desc()).limit(limit))
        return [ToolVersionSummary.model_validate(row) for row in rows.mappings()]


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
        await _require_history_tool(session, tool_id)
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
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        tool = await _require_history_tool(session, tool_id)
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
    dependencies=[authorize(_TOOL_WRITER, detail=tools._TOOL_ADMIN_MESSAGE)],
)
async def restore_tool_version(
    tool_id: tools.ToolIdPath,
    revision: ToolVersionPath,
    request: RestoreToolVersionRequest,
    current_user: tools.CurrentUser,
) -> tools.ToolDetail:
    document = await get_tool_version(tool_id, revision, current_user)
    if document.configuration.get("sandbox_mode") != "deno" or document.function_code is None:
        raise ApiError(
            409, "tool_version_runtime_unsupported", "Migrate this historical runtime explicitly before restoring it."
        )
    try:
        patch = tools.ToolUpdateRequest.model_validate(
            {
                **document.configuration,
                "description": document.description,
                "function_code": document.function_code,
                "expected_revision": request.expected_revision,
            }
        )
    except ValidationError as exc:
        raise ApiError(
            409, "tool_version_runtime_unsupported", "The historical definition no longer satisfies current tool rules."
        ) from exc
    return await tools._update_tool(
        patch, tool_id, current_user, restored_from_revision=revision, restored_definition=document
    )
