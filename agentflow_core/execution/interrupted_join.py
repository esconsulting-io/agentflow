"""Retain the foreground join when an execution is interrupted."""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa

from agentflow_core.cancellation import owned_call_cancellation_outcome
from agentflow_core.config.settings import settings
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.connection import tenant_write_scope
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.migration_models import ForegroundContinuation
from agentflow_core.database.outbox_contract import WriterIntentTarget
from agentflow_core.database.response_write_fences import capture_current_writer_in_session

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentflow_core.models.executable import ExecutionContext


async def preserve_interrupted_foreground_join(
    context: ExecutionContext, *, session: AsyncSession | None = None
) -> bool:
    """Cooperative system interruption may retain a join; an explicit Stop never does.

    A caller that passes ``session`` joins its open transaction; the lease expiry takes
    effect only when that caller commits.
    """
    lease, principal = current_root_turn(), get_auth_principal()
    if (
        not settings.AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED
        or context.parent_call_id is not None
        or lease is None
        or lease.run_id is None
        or principal is None
        or lease.root_call_id != context.call_id
        or (context.cancellation_token is not None and context.cancellation_token.is_set())
    ):
        return False
    if (
        await owned_call_cancellation_outcome(context.call_id, tenant=principal.tenant_name, user_id=principal.user_id)
        is not None
    ):
        return False
    async with tenant_write_scope(session) as write_session:
        writer = await capture_current_writer_in_session(
            write_session,
            WriterIntentTarget(kind="scope", conversation_id=context.conversation_id, call_id=context.call_id),
        )
        saved = await write_session.get(ForegroundContinuation, lease.run_id, with_for_update=True)
        if saved is None or saved.phase != "joined" or saved.issuer != writer.root_payload():
            return False
        # capture_current_writer locked and verified the exact live lease in this transaction.
        await write_session.execute(
            sa.text("UPDATE conversation_root_turn_leases SET expires_at=clock_timestamp() WHERE conversation_id=:id"),
            {"id": context.conversation_id},
        )
    lease.preserved_for_recovery = True
    return True
