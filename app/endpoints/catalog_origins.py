"""Content-free catalog creation evidence, behind the catalog's existing visibility."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import exists, select, text

from app.api_errors import ApiError, api_error_responses
from app.endpoints.agent_assignment_routes import AgentId, load_assignment_agent
from app.endpoints.catalog_scope import catalog_write_error_boundary, get_catalog_inspection_principal
from app.endpoints.evals import _require_private_preview_access
from app.endpoints.principal_guards import is_tenant_admin_principal
from framework.database.connection import get_async_session
from framework.database.migration_models import (
    Agent,
    ArtifactModel,
    EvaluationCandidateAttempt,
    EvaluationQuestion,
    PromptBlock,
    SkillModel,
    ToolModel,
)
from framework.error_codes import ErrorCode
from framework.extensions.catalog_exposure import is_tool_exposed_in_catalog
from framework.identity.principal import AuthenticatedPrincipal
from framework.prompts.block_registry import validate_prompt_block_name
from framework.services.access_control_service import verify_conversation_access
from framework.services.agent_lab_promotions import load_promotion_evidence
from framework.services.catalog_ownership import catalog_owners
from framework.services.catalog_scope_policy import can_read_catalog_owner

router = APIRouter(prefix="/catalog", tags=["Catalog"], dependencies=[Depends(catalog_write_error_boundary)])
CatalogResourceKind = Literal["tool", "skill", "artifact_type", "agent", "prompt_block"]


class CatalogAuthoringReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["agent_lab", "evaluation"]
    id: str
    candidate_position: int | None = Field(default=None, strict=True, ge=0)


class CatalogOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    surface: Literal["catalog_api", "chat_draft"]
    conversation_id: str | None
    draft_artifact_id: str | None
    source_part_id: str | None
    source_call_id: str | None
    model_name: str | None
    model_evidence: Literal["unrecorded", "single_source_call_model", "multiple_source_call_models"]
    definition_sha256: str
    recorded_at: datetime
    can_open_conversation: bool
    authoring_reference: CatalogAuthoringReference | None = None


async def _agent_authoring_reference(session, agent_id: str, principal: AuthenticatedPrincipal):
    # These metadata keys are server-owned creation fields. A link also requires its retained source and current ACL.
    row = (
        await session.execute(
            select(
                Agent.extra_metadata["agent_lab_origin"].label("lab"),
                Agent.extra_metadata["evaluation_origin"].label("evaluation"),
                Agent.extra_metadata["initial_configuration"].label("initial"),
            ).where(Agent.id == agent_id)
        )
    ).one_or_none()
    if row is None:
        raise ApiError(404, ErrorCode.CATALOG_RESOURCE_NOT_FOUND, "Catalog resource not found")
    # Ordinary clones intentionally drop this receipt. Older inherited origin metadata alone cannot prove a source.
    if not isinstance(row.initial, dict) or not isinstance(row.initial.get("fingerprint"), str):
        return None
    if isinstance(row.lab, dict) and isinstance(row.lab.get("session_id"), str):
        session_id = row.lab["session_id"]
        if not await verify_conversation_access(session_id, principal.user_id, session=session):
            return None

        try:
            await load_promotion_evidence(session_id, row.lab)
        except ValueError:
            return None
        return CatalogAuthoringReference(kind="agent_lab", id=session_id)
    if isinstance(row.evaluation, dict) and isinstance(row.evaluation.get("run_id"), str):
        run_id, position = row.evaluation["run_id"], row.evaluation.get("candidate_position")
        if type(position) is not int or position < 0 or principal.principal_kind != "human":
            return None

        try:
            if await _require_private_preview_access(run_id, principal):
                return None
        except HTTPException as exc:
            if exc.status_code in {403, 404}:
                return None
            raise
        present = await session.scalar(
            select(
                exists().where(
                    EvaluationQuestion.run_id == run_id,
                    EvaluationCandidateAttempt.question_id == EvaluationQuestion.id,
                    EvaluationCandidateAttempt.candidate_position == position,
                )
            )
        )
        if present:
            return CatalogAuthoringReference(kind="evaluation", id=run_id, candidate_position=position)
    return None


_AGENT_ID_ADAPTER = TypeAdapter(AgentId)
_UUID_ADAPTER = TypeAdapter(UUID)


@router.get(
    "/{resource_kind}/{resource_id}/origin", response_model=CatalogOrigin, responses=api_error_responses(403, 404, 503)
)
async def get_catalog_origin(
    resource_kind: Annotated[CatalogResourceKind, Path(description="Catalog resource kind")],
    resource_id: Annotated[
        str,
        Path(
            min_length=1, max_length=255, description="UUID for tools/skills/artifacts, exact agent ID or prompt slug"
        ),
    ],
    principal: Annotated[AuthenticatedPrincipal, Depends(get_catalog_inspection_principal)],
    owner_agent_id: Annotated[
        str | None, Query(min_length=1, description="Prompt block owning agent, when inspecting an owned definition")
    ] = None,
) -> CatalogOrigin:
    detail = "Tenant admin permission required to inspect creation details."
    if not await is_tenant_admin_principal(principal, detail=detail):
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.CATALOG_ORIGIN_FORBIDDEN, detail)
    try:
        if resource_kind == "prompt_block":
            id = validate_prompt_block_name(resource_id)
        elif resource_kind == "agent":
            id = _AGENT_ID_ADAPTER.validate_python(resource_id)
        else:
            id = str(_UUID_ADAPTER.validate_python(resource_id))
    except (ValidationError, ValueError) as exc:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("path", "resource_id"), "msg": str(exc), "input": resource_id}]
        ) from exc
    if owner_agent_id is not None and resource_kind != "prompt_block":
        raise ApiError(422, ErrorCode.CATALOG_ORIGIN_OWNER_INVALID, "Only prompt block origins accept an owning agent")
    async with get_async_session() as session:
        if resource_kind == "agent":
            await load_assignment_agent(id, principal, session=session)
            readable = True
        elif resource_kind == "prompt_block":
            row = (
                await session.execute(
                    select(PromptBlock.owner_scope).where(
                        PromptBlock.name == id,
                        PromptBlock.is_active.is_(True),
                        PromptBlock.owner_agent_id == owner_agent_id
                        if owner_agent_id is not None
                        else PromptBlock.owner_agent_id.is_(None),
                    )
                )
            ).one_or_none()
            if owner_agent_id is not None:
                await load_assignment_agent(owner_agent_id, principal, session=session)
            readable = row is not None and can_read_catalog_owner(row.owner_scope, principal)
        elif resource_kind == "tool":
            row = (
                await session.execute(select(ToolModel.name, ToolModel.archived_at).where(ToolModel.id == UUID(id)))
            ).one_or_none()
            readable = row is not None and row.archived_at is None and is_tool_exposed_in_catalog(row.name)
        else:
            model = SkillModel if resource_kind == "skill" else ArtifactModel
            active = await session.scalar(select(model.id).where(model.id == UUID(id), model.is_active.is_(True)))
            owners = await catalog_owners(session, resource_kind, [id]) if active is not None else {}
            readable = id in owners and can_read_catalog_owner(owners[id], principal)
        if not readable:
            raise ApiError(
                status.HTTP_404_NOT_FOUND, ErrorCode.CATALOG_RESOURCE_NOT_FOUND, "Catalog resource not found"
            )
        # Creation receipts use the shared prompt slug. Never attribute that receipt to an agent-owned shadow.
        if resource_kind == "prompt_block" and owner_agent_id is not None:
            raise ApiError(404, ErrorCode.CATALOG_ORIGIN_NOT_RECORDED, "Creation details were not recorded")
        origin = (
            (
                await session.execute(
                    text("""
            SELECT surface, conversation_id, draft_artifact_id, source_part_id, source_call_id,
                   model_name, model_evidence, definition_sha256, recorded_at
            FROM catalog_origin_receipts WHERE resource_kind=:kind AND resource_id=:id
            ORDER BY id DESC LIMIT 1
        """),
                    {"kind": resource_kind, "id": id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if origin is None:
            raise ApiError(
                status.HTTP_404_NOT_FOUND, ErrorCode.CATALOG_ORIGIN_NOT_RECORDED, "Creation details were not recorded"
            )
        can_open = origin["conversation_id"] is not None and await verify_conversation_access(
            origin["conversation_id"], principal.user_id, session=session
        )
        reference = await _agent_authoring_reference(session, id, principal) if resource_kind == "agent" else None
        return CatalogOrigin(**origin, can_open_conversation=can_open, authoring_reference=reference)
