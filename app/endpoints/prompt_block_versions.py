"""Prior stored prompt definitions, restored without rewinding live assignments or ownership."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
from typing import Annotated, Literal

from fastapi import APIRouter, Path, Query
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import ApiError, api_error_responses
from app.endpoints import prompt_blocks as blocks
from framework.database.base import PromptBlockData
from framework.database.connection import get_database
from framework.database.migration_models import PromptBlockDefinitionVersion
from framework.database.postgresql import PostgreSQLDatabase
from framework.database.prompt_block_history import PROMPT_DEFINITION_FIELDS, prompt_definition_document
from framework.services.catalog_audit_service import record_catalog_mutation

router = APIRouter(prefix="/prompt-blocks", tags=["prompt-blocks"])
Revision = Annotated[int, Path(ge=1, le=2_147_483_647)]


class PromptHistoricalDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str
    description: str
    message: Literal["system", "user"]
    type: Literal["static", "dynamic"]
    mode: Literal["cached", "real_time"]
    scope: Literal["conversation", "turn"]
    tags: list[str]
    order: int | None
    ttl: int | None
    body: str | None


class PromptDefinitionDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    definition: PromptHistoricalDefinition
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def verify_source(self) -> PromptDefinitionDocument:
        source = self.definition.model_dump(mode="json")
        encoded = json.dumps(source, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if hashlib.sha256(encoded).hexdigest() != self.sha256:
            raise ValueError("Retained prompt definition does not match its digest")
        return self


class PromptVersionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int
    superseded_at: datetime
    superseded_by_user_id: str | None


class PromptDefinitionChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str
    current: JsonValue
    previous: JsonValue


class PromptVersionComparison(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_revision: int
    changes: list[PromptDefinitionChange]


class RestorePromptVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1, le=2_147_483_647)


async def _current(
    db: PostgreSQLDatabase,
    session: AsyncSession,
    name: str,
    owner_agent_id: str | None,
    principal: blocks.AuthenticatedPrincipal,
    *,
    for_update: bool = False,
) -> PromptBlockData:
    row = await db.get_prompt_block(name, owner_agent_id=owner_agent_id, session=session, for_update=for_update)
    if row is None:
        raise blocks._not_found(name)
    blocks._require_block_management(row, principal)
    return row


async def _read(session: AsyncSession, row: PromptBlockData, revision: int) -> PromptDefinitionDocument:
    document = await session.scalar(
        select(PromptBlockDefinitionVersion.document).where(
            PromptBlockDefinitionVersion.prompt_block_id == row.id, PromptBlockDefinitionVersion.revision == revision
        )
    )
    if document is None:
        raise ApiError(404, "prompt_block_version_not_found", f"No stored prompt definition for revision {revision}.")
    try:
        return PromptDefinitionDocument.model_validate(document)
    except ValidationError as exc:
        raise ApiError(409, "prompt_block_version_invalid", "The retained prompt definition is invalid.") from exc


@router.get(
    "/{prompt_block_id}/versions", response_model=list[PromptVersionSummary], responses=api_error_responses(403, 404)
)
async def list_prompt_versions(
    prompt_block_id: blocks.PromptBlockIdPath,
    current_user: blocks.PromptBlockAdmin,
    owner_agent_id: blocks.OwnerAgentIdQuery = None,
    before_revision: Annotated[int | None, Query(ge=1, le=2_147_483_647)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> list[PromptVersionSummary]:
    db = await get_database()
    async with db.async_session_factory() as session:
        row = await _current(db, session, prompt_block_id, owner_agent_id, current_user)
        version = PromptBlockDefinitionVersion
        query = select(version.revision, version.superseded_at, version.superseded_by_user_id).where(
            version.prompt_block_id == row.id
        )
        if before_revision is not None:
            query = query.where(version.revision < before_revision)
        result = await session.execute(query.order_by(version.revision.desc()).limit(limit))
        return [PromptVersionSummary.model_validate(item) for item in result.mappings()]


@router.get(
    "/{prompt_block_id}/versions/{revision}",
    response_model=PromptDefinitionDocument,
    responses=api_error_responses(403, 404, 409),
)
async def get_prompt_version(
    prompt_block_id: blocks.PromptBlockIdPath,
    revision: Revision,
    current_user: blocks.PromptBlockAdmin,
    owner_agent_id: blocks.OwnerAgentIdQuery = None,
) -> PromptDefinitionDocument:
    db = await get_database()
    async with db.async_session_factory() as session:
        row = await _current(db, session, prompt_block_id, owner_agent_id, current_user)
        return await _read(session, row, revision)


@router.get(
    "/{prompt_block_id}/versions/{revision}/comparison",
    response_model=PromptVersionComparison,
    responses=api_error_responses(403, 404, 409),
)
async def compare_prompt_version(
    prompt_block_id: blocks.PromptBlockIdPath,
    revision: Revision,
    current_user: blocks.PromptBlockAdmin,
    owner_agent_id: blocks.OwnerAgentIdQuery = None,
) -> PromptVersionComparison:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        row = await _current(db, session, prompt_block_id, owner_agent_id, current_user)
        prior = (await _read(session, row, revision)).definition.model_dump(mode="json")
        current = prompt_definition_document(row.name, row.model_dump(mode="json"))["definition"]
    return PromptVersionComparison(
        current_revision=row.revision,
        changes=[
            PromptDefinitionChange(field=field, current=current[field], previous=prior[field])
            for field in PROMPT_DEFINITION_FIELDS
            if current[field] != prior[field]
        ],
    )


@router.post(
    "/{prompt_block_id}/versions/{revision}/restore",
    response_model=blocks.PromptBlockDetail,
    responses=api_error_responses(403, 404, 409, 422),
)
async def restore_prompt_version(
    prompt_block_id: blocks.PromptBlockIdPath,
    revision: Revision,
    request: RestorePromptVersionRequest,
    current_user: blocks.PromptBlockAdmin,
    owner_agent_id: blocks.OwnerAgentIdQuery = None,
) -> blocks.PromptBlockDetail:
    db = await get_database()
    async with db.async_session_factory() as session:
        row = await _current(db, session, prompt_block_id, owner_agent_id, current_user, for_update=True)
        historical = (await _read(session, row, revision)).definition
        if historical.name != row.name or historical.type != row.type:
            raise ApiError(409, "prompt_block_version_incompatible", "The historical prompt identity is incompatible.")
        try:
            patch = blocks.PromptBlockUpdateRequest.model_validate(
                {**historical.model_dump(exclude={"name"}), "expected_revision": request.expected_revision}
            )
            updates = blocks._validated_update_payload(patch)
            blocks._validate_body_payload(row.name, updates, block_type=row.type)
            updates = blocks._updates_with_resolved_prompt_block_metadata_or_400(
                row.name, updates, default_message=row.message, default_mode=row.mode, default_scope=row.scope
            )
        except ValidationError as exc:
            raise ApiError(
                409,
                "prompt_block_version_incompatible",
                "The historical prompt no longer satisfies current authoring rules.",
            ) from exc
        if owner_agent_id is None:
            # Reuse the registered-code/template compatibility rules of ordinary shared-block edits.
            updated = await blocks._update_prompt_block_impl(row.name, patch, current_user, session=session)
        else:
            updated = await blocks._update_prompt_block_or_conflict(
                db,
                row.name,
                updates,
                expected_revision=request.expected_revision,
                session=session,
                actor_user_id=current_user.user_id,
                owner_agent_id=owner_agent_id,
            )
        response = blocks._detail(row.name, updated, current_user)
        await record_catalog_mutation(
            session,
            current_user,
            action="prompt_block.restore",
            kind="prompt_block",
            resource_id=row.name,
            before=row.model_dump(mode="json"),
            after=response.model_dump(mode="json"),
            restored_from_revision=revision,
        )
        await session.commit()
    blocks.invalidate_prompt_block_cache(row.name, tenant_id=current_user.tenant_name)
    return response
