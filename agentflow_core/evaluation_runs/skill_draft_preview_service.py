"""Private draft comparisons use the existing evaluation queue and its durable claim."""

from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from sqlalchemy import select

from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.catalog_authoring.catalog_draft_service import require_catalog_draft
from agentflow_core.conversations.access_control_service import ConversationAccessDenied
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import ArtifactInstance, ConversationPart, EvaluationRun
from agentflow_core.domain_errors import CatalogDraftError
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.evaluation_runs.skill_preview_acceptance import preview_plan, store_preview_receipt
from agentflow_core.models.skill_preview import SkillPreviewReceipt, SkillPreviewResult, skill_definition_sha256
from agentflow_core.security.redaction import redact_text
from agentflow_core.skills.draft import SkillDraftContent
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def require_private_preview_access(run_id: str, user_id: str, *, session: "AsyncSession | None" = None) -> bool:
    """Read only access identifiers before loading private questions, answers or judge reviews."""
    async with session_scope(await get_database(), session) as read_session:
        scope = EvaluationRun.agent_configuration["skill_preview"]
        row = (
            await read_session.execute(
                select(
                    scope.astext.is_not(None), scope["source"]["draft_id"].astext, scope["draft_conversation_id"].astext
                ).where(EvaluationRun.id == run_id)
            )
        ).one_or_none()
    if row is None or not row[0]:
        return False
    if row[1] is None or row[2] is None:
        raise ConversationAccessDenied()
    draft = await require_catalog_draft(row[1], "skill", user_id)
    if draft.conversation_id != row[2]:
        raise ConversationAccessDenied()
    return True


async def project_receipt(
    receipt: SkillPreviewReceipt, *, session: "AsyncSession | None" = None
) -> SkillPreviewReceipt:
    run: Any = await EvaluationRunService.get_run(run_id=receipt.run_id)
    if run is None:
        raise CatalogDraftError("The retained skill preview run no longer exists")
    plan = preview_plan(run.agent_configuration)
    if plan is None or canonical_json_hash(plan.model_dump(mode="json")) != receipt.request_sha256:
        raise CatalogDraftError("The retained skill preview does not match its accepted request")
    attempts = [attempt for question in run.questions for attempt in question.candidate_attempts]
    conversations = [attempt.conversation_id for attempt in attempts if attempt.conversation_id is not None]
    async with session_scope(await get_database(), session) as read_session:
        triggered = (
            set(
                await read_session.scalars(
                    select(ConversationPart.conversation_id)
                    .where(
                        ConversationPart.conversation_id.in_(conversations),
                        ConversationPart.part_type == "tool_request",
                        ConversationPart.tool_name == "load_skill",
                        ConversationPart.input_data["skill_name"].astext == plan.source.definition.name,
                    )
                    .distinct()
                )
            )
            if conversations
            else set()
        )
    results = []
    for question in sorted(run.questions, key=lambda item: item.position):
        case = plan.cases[question.position]
        for position in (0, 1):
            choices = [attempt for attempt in question.candidate_attempts if attempt.candidate_position == position]
            attempt = max(choices, key=lambda item: item.attempt_number)
            observed = (
                True if attempt.conversation_id in triggered else False if attempt.status == "completed" else None
            )
            judges = [judge for judge in attempt.judge_attempts if judge.status == "completed" and judge.verdict]
            verdict = max(judges, key=lambda item: item.attempt_number).verdict.get("verdict") if judges else None
            results.append(
                SkillPreviewResult(
                    case_position=question.position,
                    candidate_position=position,
                    status=attempt.status,
                    answer_preview=redact_text(attempt.candidate_answer, max_chars=4096)
                    if attempt.candidate_answer
                    else None,
                    triggered=observed,
                    should_trigger=case.should_trigger,
                    trigger_matches=observed == case.should_trigger if observed is not None else None,
                    quality_verdict=verdict,
                    error=redact_text(attempt.error, max_chars=500) if attempt.error else None,
                )
            )
    return receipt.model_copy(update={"status": run.status, "results": results})


def _receipt_for_source(receipt: SkillPreviewReceipt, source_sha: str) -> SkillPreviewReceipt:
    return receipt.model_copy(update={"superseded": source_sha != receipt.source_sha256})


async def latest_preview(
    draft_id: str, user_id: str, *, request_id: UUID | None = None, session: "AsyncSession | None" = None
) -> tuple[str, SkillPreviewReceipt | None]:
    draft = await require_catalog_draft(draft_id, "skill", user_id)
    source_sha = skill_definition_sha256(SkillDraftContent.model_validate(draft.content))
    stored = draft.state.get("preview")
    if request_id is not None:
        async with session_scope(await get_database(), session) as read_session:
            part: Any = await read_session.scalar(
                select(ConversationPart).where(
                    ConversationPart.id == f"skill_preview_{draft_id}_{request_id}",
                    ConversationPart.conversation_id == draft.conversation_id,
                    ConversationPart.extra_metadata["skill_draft_preview"].astext == draft_id,
                )
            )
        stored = (
            SkillPreviewReceipt.model_validate_json(part.content).model_dump(mode="json") if part is not None else None
        )
    if stored is None:
        return source_sha, None
    receipt = SkillPreviewReceipt.model_validate(stored)
    if receipt.draft_conversation_id != draft.conversation_id:
        raise CatalogDraftError("The skill preview belongs to another draft conversation")
    receipt = await project_receipt(receipt, session=session)
    return source_sha, _receipt_for_source(receipt, source_sha)


async def publish_preview(run_id: str, *, session: "AsyncSession | None" = None) -> None:
    """Worker completion retains results and feedback; GET never writes or repeats provider work."""
    async with session_scope(await get_database(), session) as read_session:
        configuration = await read_session.scalar(
            select(EvaluationRun.agent_configuration).where(EvaluationRun.id == run_id)
        )
    plan = preview_plan(cast(dict[str, Any] | None, configuration))
    if plan is None:
        return
    db = await get_database()
    async with write_scope(db, session) as write_session:
        draft: Any = await write_session.scalar(
            select(ArtifactInstance).where(ArtifactInstance.id == plan.source.draft_id).with_for_update()
        )
        if draft is None or draft.conversation_id != plan.draft_conversation_id:
            return
        part = await write_session.get(ConversationPart, f"skill_preview_{plan.source.draft_id}_{plan.request_id}")
        if part is None:
            raise CatalogDraftError("The accepted skill preview receipt is missing")
        receipt = await project_receipt(
            SkillPreviewReceipt.model_validate_json(cast(str, part.content)), session=write_session
        )
        if receipt.status not in {"completed", "failed", "cancelled"}:
            return
        source_sha = skill_definition_sha256(SkillDraftContent.model_validate(draft.content))
        receipt = _receipt_for_source(receipt, source_sha)
        await store_preview_receipt(
            write_session, draft, receipt, latest=draft.state.get("preview", {}).get("run_id") == run_id, terminal=True
        )
