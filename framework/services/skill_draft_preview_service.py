"""Private draft comparisons use the existing evaluation queue and its durable claim."""

from typing import Any, cast
from uuid import UUID

from sqlalchemy import select

from framework.artifacts.json_contract import canonical_json_hash
from framework.database.connection import get_database
from framework.database.migration_models import ArtifactInstance, ConversationPart, EvaluationRun
from framework.models.skill_preview import (
    SkillPreviewReceipt,
    SkillPreviewResult,
    SkillPreviewRun,
    skill_definition_sha256,
)
from framework.security.redaction import redact_text
from framework.services.access_control_service import ConversationAccessDenied, require_conversation_access
from framework.services.catalog_draft_service import CatalogDraftError, require_catalog_draft
from framework.services.conversation_service import ConversationService
from framework.skills.draft import SkillDraftContent
from framework.utils.datetime_utils import utc_now_aware


class SkillPreviewReplay(Exception):
    def __init__(self, run_id: str):
        self.run_id = run_id


def preview_plan(configuration: dict[str, Any] | None) -> SkillPreviewRun | None:
    value = configuration.get("skill_preview") if configuration is not None else None
    return SkillPreviewRun.model_validate(value) if value is not None else None


async def require_private_preview_access(run_id: str, user_id: str) -> bool:
    """Read only access identifiers before loading private questions, answers or judge reviews."""
    async with (await get_database()).async_session_factory() as session:
        scope = EvaluationRun.agent_configuration["skill_preview"]
        row = (
            await session.execute(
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


async def _store(session, draft, receipt: SkillPreviewReceipt, *, latest: bool, terminal: bool) -> None:
    await ConversationService.add_system_event_part(
        conversation_id=draft.conversation_id,
        part_id=f"skill_preview_{receipt.draft_id}_{receipt.request_id}",
        content=receipt.model_dump_json(),
        extra_metadata={
            "ui_hidden": True,
            "show_in_history": latest and terminal,
            "skill_draft_preview": receipt.draft_id,
        },
        session=session,
    )
    if latest:
        draft.state = {**draft.state, "preview": receipt.model_dump(mode="json")}
        draft.updated_at = utc_now_aware()


async def accept_preview(session, *, run_id: str, plan: SkillPreviewRun) -> None:
    """The evaluation transaction owns the source lock, initial receipt and queued job together."""
    draft: Any = await session.scalar(
        select(ArtifactInstance).where(ArtifactInstance.id == plan.source.draft_id).with_for_update()
    )
    if (
        draft is None
        or draft.artifact_type != "draft_skill"
        or draft.draft_owner_call_id is not None
        or draft.conversation_id != plan.draft_conversation_id
    ):
        raise CatalogDraftError("The skill draft no longer exists in its accepted conversation")
    await require_conversation_access(
        plan.draft_conversation_id, plan.actor_user_id, required_access_level="editor", session=session
    )
    if draft.state.get("created") or draft.state.get("discarded"):
        raise CatalogDraftError("Preview the draft before registering or discarding it")
    if skill_definition_sha256(SkillDraftContent.model_validate(draft.content)) != plan.source.content_sha256:
        raise CatalogDraftError("The skill draft changed. Review it before starting a preview")
    existing = await session.get(ConversationPart, f"skill_preview_{plan.source.draft_id}_{plan.request_id}")
    if existing is not None:
        receipt = SkillPreviewReceipt.model_validate_json(existing.content)
        if receipt.request_sha256 != canonical_json_hash(plan.model_dump(mode="json")):
            raise CatalogDraftError("The preview request identity was already used for different inputs")
        raise SkillPreviewReplay(receipt.run_id)
    previous = draft.state.get("preview")
    if previous is not None:
        previous = SkillPreviewReceipt.model_validate(previous)
        status = await session.scalar(select(EvaluationRun.status).where(EvaluationRun.id == previous.run_id))
        if status in {"queued", "running"}:
            raise CatalogDraftError("A preview is already running for this draft")
        await _store(session, draft, previous, latest=False, terminal=False)
    receipt = SkillPreviewReceipt(
        request_id=plan.request_id,
        draft_id=plan.source.draft_id,
        draft_conversation_id=plan.draft_conversation_id,
        actor_user_id=plan.actor_user_id,
        source_sha256=plan.source.content_sha256,
        request_sha256=canonical_json_hash(plan.model_dump(mode="json")),
        run_id=run_id,
        status="queued",
        max_cost_usd=plan.max_cost_usd,
        started_at=utc_now_aware(),
    )
    await _store(session, draft, receipt, latest=True, terminal=False)


async def project_receipt(receipt: SkillPreviewReceipt) -> SkillPreviewReceipt:
    from framework.services.evaluation_run_service import EvaluationRunService

    run: Any = await EvaluationRunService.get_run(run_id=receipt.run_id)
    if run is None:
        raise CatalogDraftError("The retained skill preview run no longer exists")
    plan = preview_plan(run.agent_configuration)
    if plan is None or canonical_json_hash(plan.model_dump(mode="json")) != receipt.request_sha256:
        raise CatalogDraftError("The retained skill preview does not match its accepted request")
    attempts = [attempt for question in run.questions for attempt in question.candidate_attempts]
    conversations = [attempt.conversation_id for attempt in attempts if attempt.conversation_id is not None]
    async with (await get_database()).async_session_factory() as session:
        triggered = (
            set(
                await session.scalars(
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


async def latest_preview(
    draft_id: str, user_id: str, *, request_id: UUID | None = None
) -> tuple[str, SkillPreviewReceipt | None]:
    draft = await require_catalog_draft(draft_id, "skill", user_id)
    source_sha = skill_definition_sha256(SkillDraftContent.model_validate(draft.content))
    stored = draft.state.get("preview")
    if request_id is not None:
        async with (await get_database()).async_session_factory() as session:
            part: Any = await session.scalar(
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
    receipt = await project_receipt(receipt)
    return source_sha, receipt.model_copy(update={"superseded": source_sha != receipt.source_sha256})


async def publish_preview(run_id: str) -> None:
    """Worker completion retains results and feedback; GET never writes or repeats provider work."""
    async with (await get_database()).async_session_factory() as session:
        configuration = await session.scalar(
            select(EvaluationRun.agent_configuration).where(EvaluationRun.id == run_id)
        )
    plan = preview_plan(cast(dict[str, Any] | None, configuration))
    if plan is None:
        return
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        draft: Any = await session.scalar(
            select(ArtifactInstance).where(ArtifactInstance.id == plan.source.draft_id).with_for_update()
        )
        if draft is None or draft.conversation_id != plan.draft_conversation_id:
            return
        part = await session.get(ConversationPart, f"skill_preview_{plan.source.draft_id}_{plan.request_id}")
        if part is None:
            raise CatalogDraftError("The accepted skill preview receipt is missing")
        receipt = await project_receipt(SkillPreviewReceipt.model_validate_json(cast(str, part.content)))
        if receipt.status not in {"completed", "failed", "cancelled"}:
            return
        receipt.superseded = (
            skill_definition_sha256(SkillDraftContent.model_validate(draft.content)) != receipt.source_sha256
        )
        await _store(
            session, draft, receipt, latest=draft.state.get("preview", {}).get("run_id") == run_id, terminal=True
        )
