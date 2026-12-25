"""Explicit, capped baseline-versus-draft skill checks, private to the draft's editors."""

from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import AGENT_RESOURCE_ADMIN, HUMAN_USER, authorize
from agentflow_core.app.endpoints import evals, skills
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.principal_guards import require_user_principal
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.catalog.evaluation_config_integrity import capture_configuration
from agentflow_core.catalog_authoring.catalog_draft_service import require_catalog_draft
from agentflow_core.conversations.access_control_service import ConversationAccessDenied
from agentflow_core.domain_errors import CatalogDraftError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.evaluation_runs.skill_draft_preview_service import latest_preview
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.skill_preview import (
    SkillPreviewCase,
    SkillPreviewDefinition,
    SkillPreviewReceipt,
    SkillPreviewRun,
    skill_definition_sha256,
)
from agentflow_core.skills.draft import SkillDraftContent
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service

router = APIRouter(tags=["skills"])
CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_principal)]


class SkillDraftPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    reviewed_definition: SkillDraftContent
    agent_id: StrictStr = Field(min_length=1, max_length=255)
    cases: list[SkillPreviewCase] = Field(min_length=1, max_length=3)
    max_cost_usd: Decimal = Field(gt=0, le=10, max_digits=10, decimal_places=8)


class SkillPreviewState(BaseModel):
    source_sha256: str
    receipt: SkillPreviewReceipt | None


@router.get(
    "/skills/drafts/{draft_id}/preview", response_model=SkillPreviewState, responses=api_error_responses(404, 409)
)
async def get_skill_preview(
    draft_id: str, current_user: CurrentUser, request_id: UUID | None = None
) -> SkillPreviewState:
    require_user_principal(current_user, detail="Skill previews require a user principal.")
    try:
        sha, receipt = await latest_preview(draft_id, current_user.user_id, request_id=request_id)
        return SkillPreviewState(source_sha256=sha, receipt=receipt)
    except ConversationAccessDenied as exc:
        raise ApiError(404, ErrorCode.SKILL_PREVIEW_NOT_FOUND, "Skill preview was not found") from exc
    except (CatalogDraftError, ValidationError) as exc:
        raise ApiError(
            409, ErrorCode.SKILL_PREVIEW_CONFLICT, "Reload the draft and its preview before continuing"
        ) from exc


@router.post(
    "/skills/drafts/{draft_id}/preview",
    response_model=SkillPreviewState,
    status_code=202,
    responses=api_error_responses(403, 404, 409, 422),
    dependencies=[
        authorize(
            HUMAN_USER,
            detail="Skill previews require an explicit user action.",
            principal=Depends(get_current_principal),
        ),
        authorize(AGENT_RESOURCE_ADMIN, detail=skills._SKILL_ADMIN_MESSAGE, principal=Depends(get_current_principal)),
    ],
)
async def start_skill_preview(
    draft_id: str,
    body: SkillDraftPreviewRequest,
    http_request: Request,
    current_user: CurrentUser,
) -> SkillPreviewState:
    """Start an asynchronous evaluation of the reviewed skill draft against the supplied test cases."""
    try:
        draft = await require_catalog_draft(draft_id, "skill", current_user.user_id)
        definition = SkillDraftContent.model_validate(draft.content)
        source_sha = skill_definition_sha256(definition)
        if skill_definition_sha256(body.reviewed_definition) != source_sha:
            raise CatalogDraftError("The draft changed. Save and review the current definition first")
        current_user = await get_execution_principal(http_request, current_user)
        await evals.validate_run_agent(body.agent_id)
        saved = await capture_configuration(body.agent_id, current_user.user_id)
        model_id = saved.model_id
        if model_id is None:
            model_id = (
                await get_tenant_llm_service().resolve_model(
                    current_user.tenant_name,
                    None,
                    task="a skill preview",
                    principal=current_user,
                )
            ).model
            saved = saved.model_copy(update={"model_id": model_id})
        judge_id, judge = await evals.evaluation_judge_config(None, principal=current_user)
        await evals.require_runnable_evaluation_models(
            current_user.tenant_name,
            principal=current_user,
            candidate_model_ids=[model_id],
            judge_model_ids=[judge.model_id],
        )
        plan = SkillPreviewRun(
            request_id=body.request_id,
            draft_conversation_id=draft.conversation_id,
            actor_user_id=current_user.user_id,
            source=SkillPreviewDefinition(
                draft_id=draft_id, agent_id=body.agent_id, content_sha256=source_sha, definition=definition
            ),
            cases=body.cases,
            max_cost_usd=body.max_cost_usd,
        )
        await EvaluationRunService.create_run(
            question_set_ids=[],
            agent_id=body.agent_id,
            candidates=[
                EvaluationModelConfig(model_id=model_id, reasoning=saved.reasoning, label=label)
                for label in ("Saved agent", "Draft skill")
            ],
            judge_agent_id=judge_id,
            judge=judge,
            execution_principal=current_user,
            idempotency_key=f"skill-preview:{draft_id}:{body.request_id}",
            max_cost_usd=body.max_cost_usd,
            snapshot_questions=[
                EvaluationQuestionInput(
                    turns=[QuestionTurn(question=case.prompt, expected_answer=case.expected_answer)]
                )
                for case in body.cases
            ],
            agent_configuration=saved.model_copy(update={"skill_preview": plan}).model_dump(mode="json"),
        )
        return await get_skill_preview(draft_id, current_user, request_id=body.request_id)
    except ConversationAccessDenied as exc:
        raise ApiError(404, ErrorCode.SKILL_PREVIEW_NOT_FOUND, "Skill preview was not found") from exc
    except ValueError as exc:
        raise ApiError(
            409,
            ErrorCode.SKILL_PREVIEW_CONFLICT,
            "The preview could not be accepted. Reload the draft and check its agent, cases and cost cap.",
        ) from exc
