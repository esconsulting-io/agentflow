"""Accepting a private skill draft preview inside the evaluation run's own transaction."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import select

from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.conversations.access_control_service import require_conversation_access
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.migration_models import ArtifactInstance, ConversationPart, EvaluationRun
from agentflow_core.domain_errors import CatalogDraftError
from agentflow_core.models.skill_preview import SkillPreviewReceipt, SkillPreviewRun, skill_definition_sha256
from agentflow_core.skills.draft import SkillDraftContent
from agentflow_core.utils.datetime_utils import utc_now_aware


class SkillPreviewReplay(Exception):
    def __init__(self, run_id: str):
        self.run_id = run_id


def preview_plan(configuration: Mapping[str, object] | None) -> SkillPreviewRun | None:
    value = configuration.get("skill_preview") if configuration is not None else None
    return SkillPreviewRun.model_validate(value) if value is not None else None


async def store_preview_receipt(session, draft, receipt: SkillPreviewReceipt, *, latest: bool, terminal: bool) -> None:
    await SystemEventStore.add_system_event_part(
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
        await store_preview_receipt(session, draft, previous, latest=False, terminal=False)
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
    await store_preview_receipt(session, draft, receipt, latest=True, terminal=False)
