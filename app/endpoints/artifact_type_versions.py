"""Inspect and restore authored artifact definitions through the current catalog writer."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Path, Query
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import ApiError, api_error_responses
from app.authorization import authorize
from app.endpoints import artifact_types as types
from framework.artifacts.history import ARTIFACT_DEFINITION_FIELDS, artifact_definition_document
from framework.database.connection import get_database
from framework.database.migration_models import ArtifactDefinitionVersion
from framework.database.postgresql import PostgreSQLDatabase

router = APIRouter(prefix="/artifact-types", tags=["Artifact Types"])
Revision = Annotated[int, Path(ge=1, le=2_147_483_647)]


class ArtifactHistoricalDefinition(types.ArtifactTypeDocument):
    render_spec: dict[str, JsonValue] | None
    example_content: dict[str, JsonValue] | None


class ArtifactDefinitionDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    definition: ArtifactHistoricalDefinition
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def verify_source(self) -> ArtifactDefinitionDocument:
        encoded = json.dumps(
            self.definition.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        if hashlib.sha256(encoded).hexdigest() != self.sha256:
            raise ValueError("Retained artifact definition does not match its digest")
        return self


class ArtifactVersionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int
    superseded_at: datetime
    superseded_by_user_id: str | None


class ArtifactDefinitionChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str
    current: JsonValue
    previous: JsonValue


class ArtifactVersionComparison(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_revision: int
    changes: list[ArtifactDefinitionChange]


class RestoreArtifactVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1, le=2_147_483_647)


async def _current(session: AsyncSession, db: PostgreSQLDatabase, artifact_type_id: UUID) -> dict[str, Any]:
    spec = await types._require_artifact_type(db, artifact_type_id, session=session)
    types._guard_editable_definition(spec)
    row = await db.get_db_artifact(id=str(artifact_type_id), include_unavailable=True, session=session)
    if row is None:
        raise types._artifact_type_not_found(artifact_type_id)
    return row


async def _read(session: AsyncSession, artifact_type_id: UUID, revision: int) -> ArtifactDefinitionDocument:
    document = await session.scalar(
        select(ArtifactDefinitionVersion.document).where(
            ArtifactDefinitionVersion.artifact_type_id == artifact_type_id,
            ArtifactDefinitionVersion.revision == revision,
        )
    )
    if document is None:
        raise ApiError(
            404, "artifact_type_version_not_found", f"No stored artifact definition for revision {revision}."
        )
    try:
        return ArtifactDefinitionDocument.model_validate(document)
    except ValidationError as exc:
        raise ApiError(409, "artifact_type_version_invalid", "The retained artifact definition is invalid.") from exc


@router.get(
    "/{artifact_type_id}/versions",
    response_model=list[ArtifactVersionSummary],
    responses=api_error_responses(403, 404, 409),
)
async def list_artifact_versions(
    artifact_type_id: types.ArtifactTypeIdPath,
    current_user: types.CurrentUser,
    before_revision: Annotated[int | None, Query(ge=1, le=2_147_483_647)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> list[ArtifactVersionSummary]:
    await types._require_artifact_type_write(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        await _current(session, db, artifact_type_id)
        version = ArtifactDefinitionVersion
        query = select(version.revision, version.superseded_at, version.superseded_by_user_id).where(
            version.artifact_type_id == artifact_type_id
        )
        if before_revision is not None:
            query = query.where(version.revision < before_revision)
        rows = await session.execute(query.order_by(version.revision.desc()).limit(limit))
        return [ArtifactVersionSummary.model_validate(row) for row in rows.mappings()]


@router.get(
    "/{artifact_type_id}/versions/{revision}",
    response_model=ArtifactDefinitionDocument,
    responses=api_error_responses(403, 404, 409),
)
async def get_artifact_version(
    artifact_type_id: types.ArtifactTypeIdPath, revision: Revision, current_user: types.CurrentUser
) -> ArtifactDefinitionDocument:
    await types._require_artifact_type_write(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        await _current(session, db, artifact_type_id)
        return await _read(session, artifact_type_id, revision)


@router.get(
    "/{artifact_type_id}/versions/{revision}/comparison",
    response_model=ArtifactVersionComparison,
    responses=api_error_responses(403, 404, 409),
)
async def compare_artifact_version(
    artifact_type_id: types.ArtifactTypeIdPath, revision: Revision, current_user: types.CurrentUser
) -> ArtifactVersionComparison:
    await types._require_artifact_type_write(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        row = await _current(session, db, artifact_type_id)
        previous = (await _read(session, artifact_type_id, revision)).definition.model_dump(mode="json")
        current = artifact_definition_document(row)["definition"]
    return ArtifactVersionComparison(
        current_revision=row["revision"],
        changes=[
            ArtifactDefinitionChange(field=field, current=current[field], previous=previous[field])
            for field in ARTIFACT_DEFINITION_FIELDS
            if current[field] != previous[field]
        ],
    )


@router.post(
    "/{artifact_type_id}/versions/{revision}/restore",
    response_model=types.ArtifactTypeDetail,
    responses=api_error_responses(403, 404, 409, 422),
    dependencies=[authorize(types._ARTIFACT_TYPE_WRITER, detail=types._ARTIFACT_TYPE_ADMIN_MESSAGE)],
)
async def restore_artifact_version(
    artifact_type_id: types.ArtifactTypeIdPath,
    revision: Revision,
    request: RestoreArtifactVersionRequest,
    current_user: types.CurrentUser,
) -> types.ArtifactTypeDetail:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        current = await _current(session, db, artifact_type_id)
        historical = (await _read(session, artifact_type_id, revision)).definition.model_dump(mode="json")
    allowed = types._DEFINITION_FIELDS
    if historical["render_spec"] is not None:
        raise ApiError(
            409,
            "artifact_type_version_incompatible",
            "Historical section-based renderers cannot be restored; keep the migrated A2MDX definition.",
        )
    if current["mdx_source"] is not None:
        allowed = frozenset({"label", "description", "body", "mdx_source", "example_data"})
    immutable = set(ARTIFACT_DEFINITION_FIELDS) - allowed
    if any(current[field] != historical[field] for field in immutable):
        raise ApiError(
            409,
            "artifact_type_version_incompatible",
            "This definition requires an explicit renderer migration before restore.",
        )
    values = {field: historical[field] for field in allowed if historical[field] is not None}
    if current["mdx_source"] is not None:
        values.pop("body", None)
    try:
        patch = types.ArtifactTypeUpdateRequest.model_validate(
            {**values, "expected_revision": request.expected_revision}
        )
        return await types._update_artifact_type(
            patch,
            artifact_type_id,
            current_user,
            restored_from_revision=revision,
            clear_summarizer_name=historical["summarizer_name"] is None and "summarizer_name" in allowed,
            restored_body=historical["body"],
        )
    except ValidationError as exc:
        raise ApiError(
            409,
            "artifact_type_version_incompatible",
            "The historical definition no longer satisfies current artifact rules.",
        ) from exc
