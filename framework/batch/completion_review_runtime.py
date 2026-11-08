"""The live sub-agent runtime for the parent-review completion policy."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from framework.batch.completion_review import (
    CompletionReviewError,
    CompletionReviewNotReady,
    CompletionReviewTimeoutError,
    load_review_state,
    publish_proposal,
)
from framework.batch.completion_review_models import CompletionReviewState
from framework.batch.job_store import current_job_claim, sub_agent_async_job_id
from framework.database.connection import get_database
from framework.database.migration_models import ConversationPart
from framework.services.conversation_service import ConversationService
from framework.utils.datetime_utils import utc_now_aware

if TYPE_CHECKING:
    from framework.agents._models import _RunState
    from framework.models.executable import ExecutionContext


class CompletionReviewRuntime:
    """Review state is durable; execution state stays in canonical parts and the native budget checkpoint."""

    def __init__(self, context: ExecutionContext) -> None:
        if not context.conversation_id or not context.parent_call_id:
            raise CompletionReviewError("Completion review requires a delegated conversation")
        self.context = context
        claim = current_job_claim()
        expected_job_id = sub_agent_async_job_id(context.conversation_id, context.call_id)
        if claim is None or claim.job_id != expected_job_id:
            raise PermissionError("Completion review requires the current sub-agent processing claim")
        self.ownership = claim
        self.state: CompletionReviewState | None = None
        self.consumed_revision = 0

    async def load(self) -> CompletionReviewState:
        self.state = await load_review_state(self.ownership)
        if self.state.phase == "expired":
            raise CompletionReviewTimeoutError("Completion review expired")
        if utc_now_aware() >= self.state.execution_deadline:
            raise CompletionReviewTimeoutError("Original completion-review execution deadline has expired")
        return self.state

    async def reserve_turn(self, appended_part_ids: set[str]) -> bool:
        """Record which durable parent inputs this next model call will consume."""
        state = await self.load()
        db = await get_database()
        async with db.async_session_factory() as session:
            query = select(ConversationPart.id).where(
                ConversationPart.conversation_id == self.context.conversation_id,
                ConversationPart.parent_call_id == self.context.call_id,
                ConversationPart.root_call_id == self.context.root_call_id,
                ConversationPart.part_type == "user",
                ConversationPart.replaced_at.is_(None),
                ConversationPart.extra_metadata["injected"].astext == "true",
            )
            if appended_part_ids:
                query = query.where(ConversationPart.id.not_in(appended_part_ids))
            pending = await session.scalar(query.limit(1))
        if pending is not None:
            return False
        self.consumed_revision = state.input_revision
        return True

    async def propose(self, run_state: _RunState) -> bool:
        candidate = run_state.turn_state.completed_assistant_turn
        if candidate is None or not candidate.content or candidate.durable_text_part_id is None:
            raise CompletionReviewError("Completion review requires a durable nonempty final assistant turn")
        part = await ConversationService.get_conversation_part(
            candidate.durable_text_part_id, conversation_id=self.context.conversation_id
        )
        if part is None:
            raise CompletionReviewError("Completion proposal source is missing")
        try:
            self.state = await publish_proposal(
                self.ownership,
                part=part,
                consumed_revision=self.consumed_revision,
                now=utc_now_aware(),
            )
        except CompletionReviewNotReady:
            return False
        return True

    async def accepted_result(self) -> str | None:
        state = await self.load()
        if state.phase != "accepted":
            return None
        part = await ConversationService.get_conversation_part(
            state.proposal_part_id, conversation_id=self.context.conversation_id
        )
        if (
            part is None
            or part.replaced_at is not None
            or part.id != state.proposal_part_id
            or part.call_id != self.context.call_id
            or part.parent_call_id != self.context.call_id
            or part.root_call_id != self.context.root_call_id
            or not isinstance(part.content, str)
            or not part.content
            or part.status != "completed"
            or part.error_info is not None
            or part.extra_metadata.get("completion_proposal") is not True
        ):
            raise CompletionReviewError("Accepted completion proposal is missing or changed")
        return part.content
