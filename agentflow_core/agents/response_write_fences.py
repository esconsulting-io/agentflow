"""Bind standalone executions and response roots to their conversation writer."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from agentflow_core.chat_runs import agent_chat_runtime
from agentflow_core.chat_runs.agent_chat_runtime import error_payload_from_exception
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.access_control_service import require_conversation_access
from agentflow_core.database.job_control import job_claim
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.response_write_fences import _identity, _response_root
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution_contract import RootTurnAuthorityLost


@contextmanager
def bind_response_root(root_call_id: str) -> Iterator[None]:
    token = _response_root.set(_identity(root_call_id))
    try:
        yield
    finally:
        _response_root.reset(token)


@asynccontextmanager
async def standalone_conversation_writer(
    *,
    conversation_id: str | None,
    call_id: str | None,
    parent_call_id: str | None,
    user_id: str | None,
    message_id: str | None,
    agent_id: str | None,
) -> AsyncIterator[Any]:
    """Adopt only a genuine otherwise-unowned root; an existing delegate never becomes a new root."""

    if conversation_id is None:
        yield None
        return
    lease = current_root_turn()
    if lease is not None:
        if lease.authority.conversation_id != conversation_id or lease.run_id is None:
            raise RootTurnAuthorityLost("Nested execution does not own this conversation")
        yield None
        return
    if job_claim.current_job_claim() is not None:
        yield None  # each persistence/dispatch guard proves the actual request and claim
        return
    if parent_call_id is not None:
        raise RootTurnAuthorityLost("Persisted delegated execution requires its actual parent or claimed job")
    principal = get_auth_principal()
    if principal is None or (user_id is not None and user_id != principal.user_id):
        raise RootTurnAuthorityLost("Persisted standalone execution requires its verified canonical actor")
    await require_conversation_access(conversation_id, principal.user_id, required_access_level="editor")
    run = await ConversationService.create_run(
        conversation_id=conversation_id,
        message_id=message_id,
        root_call_id=call_id,
        user_id=principal.user_id,
        metadata={"source": "standalone", "agent_id": agent_id},
    )
    try:
        async with hold_root_turn(
            tenant_id=principal.tenant_name, conversation_id=conversation_id, run_id=run.id
        ) as owned:
            with bind_root_turn(owned):
                try:
                    yield run
                except BaseException as exc:
                    await agent_chat_runtime.settle_conversation_run(
                        run_id=run.id,
                        status="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                        error_info=error_payload_from_exception(exc),
                    )
                    raise
    except BaseException:
        # Acquisition may fail before binding; settle only this actual newly admitted run.
        await agent_chat_runtime.settle_conversation_run(
            run_id=run.id, status="failed", error_info={"error_type": "RootTurnAdmissionFailed"}
        )
        raise
