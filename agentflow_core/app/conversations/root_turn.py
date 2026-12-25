"""Apply a truncation under the caller's lease or acquire a temporary one."""

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import resolved_tenant_name
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn


async def truncate_from_user_part(
    conversation_id: str, part_id: str, *, preserve_part_id: str | None = None
) -> tuple[int, bool]:
    """Replace one user turn's tail under root ownership and invalidate its covered checkpoint.

    Regeneration reuses its actual root lease. Manual truncation acquires the same lease without
    inventing a conversation run; its caller holds admission while cancelling earlier runs.
    """

    async def apply() -> tuple[int, bool]:
        part = await ConversationService.get_conversation_part(part_id, conversation_id=conversation_id)
        if part is None or part.part_type != "user" or part.parent_call_id is not None or part.replaced_at is not None:
            return 0, False
        conversation = await ConversationService.get_conversation(conversation_id)
        if conversation is None:
            raise ValueError("Conversation disappeared during truncation")
        checkpoint = conversation.metadata.get(ConversationService.MEMORY_CHECKPOINT_METADATA_KEY)
        covered = checkpoint.get("covered_until_seq") if isinstance(checkpoint, dict) else None
        invalidated = isinstance(covered, int) and part.seq <= covered
        count = await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id, from_seq=part.seq, preserve_part_id=preserve_part_id
        )
        if not count:
            return 0, False
        return count, invalidated

    lease = current_root_turn()
    if lease is not None:
        if lease.authority.conversation_id != conversation_id:
            raise ValueError("Truncation belongs to a different root turn")
        lease.check()
        return await apply()

    tenant = resolved_tenant_name()
    if tenant is None:
        raise ValueError("Truncation requires a tenant")
    async with hold_root_turn(
        tenant_id=tenant, conversation_id=conversation_id, acquisition_timeout_seconds=0
    ) as lease:
        with bind_root_turn(lease):
            return await apply()
