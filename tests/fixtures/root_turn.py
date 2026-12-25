"""Root-turn ownership: a seam for endpoint tests that stub the database, and a real turn for those that do not."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
import contextlib
import time
from types import SimpleNamespace
from typing import Any
import uuid

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.database.job_control.root_turn_authority import RootTurnAuthority, RootTurnLease
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn


@contextlib.asynccontextmanager
async def owned_root_turn(
    *, tenant_id: str | None, conversation_id: str, **_kwargs: Any
) -> AsyncIterator[RootTurnLease]:
    """Grant the turn immediately and release it like the real holder; the lease is covered by integration tests."""
    lease = RootTurnLease(
        RootTurnAuthority(conversation_id, uuid.uuid4(), 1, "endpoint-test", tenant_id or "endpoint-test-tenant"),
        time.monotonic() + 60,
    )
    try:
        yield lease
    finally:
        lease.released = True


@contextlib.contextmanager
def unbound_root_turn(_lease: RootTurnLease) -> Iterator[None]:
    """Leave the granted lease unbound: it has no lease row, so a real database fence would revoke it."""
    yield


def patch_root_turn_ownership(monkeypatch: Any, exec_mod: Any, *, direct_mod: Any | None = None) -> None:
    """Replace the lease, its conversation reload and admitted-input enrichment in stubbed chat tests.

    The granted lease is never bound, so writes that reach a real database run as
    independent writers instead of fencing against a lease row that does not exist.
    """
    resolved: dict[str, Any] = {}
    resolve_chat_conversation = exec_mod._resolve_chat_conversation

    async def remember_resolved_conversation(**kwargs: Any) -> Any:
        result = await resolve_chat_conversation(**kwargs)
        resolve_result, _origin_sync_pending = result
        resolved[resolve_result.conversation.id] = resolve_result.conversation
        return result

    async def reload_resolved_conversation(conversation_id: str, **_kwargs: Any) -> Any:
        return resolved[conversation_id]

    async def complete_admitted_user_message(**_kwargs: Any) -> None:
        return None

    async def accept_stub_chat_turn(**kwargs: Any) -> dict[str, Any]:
        # This profile already owns conversation/run storage; do not send its
        # non-persisted conversation IDs through the real acceptance transaction.
        await exec_mod.agent_chat_runtime.start_conversation_run(
            conversation_id=kwargs["conversation_id"],
            message_id=kwargs["message_id"],
            root_call_id=kwargs["root_call_id"],
            user_id=kwargs["user_id"],
            agent_id=kwargs["agent_id"],
            stream=kwargs["stream"],
            origin_type=kwargs["origin_type"],
            execution_kind="foreground",
            client_call_id=kwargs["client_call_id"],
            accepted_request=kwargs["accepted_request"],
            run_id=kwargs["run_id"],
        )
        return kwargs["accepted_request"]

    async def no_orphaned_run(_run: Any) -> None:
        return None

    monkeypatch.setattr(exec_mod, "accept_chat_turn", accept_stub_chat_turn)
    monkeypatch.setattr(exec_mod, "hold_root_turn", owned_root_turn)
    monkeypatch.setattr(exec_mod, "bind_root_turn", unbound_root_turn)
    monkeypatch.setattr(exec_mod.ConversationService, "reap_orphaned_run", no_orphaned_run)
    monkeypatch.setattr(exec_mod, "_resolve_chat_conversation", remember_resolved_conversation)
    monkeypatch.setattr(exec_mod, "reload_chat_conversation_for_turn", reload_resolved_conversation)
    monkeypatch.setattr(exec_mod.ConversationService, "complete_admitted_user_message", complete_admitted_user_message)
    if direct_mod is not None:
        resolve_direct_conversation = direct_mod.resolve_or_create_conversation

        async def remember_direct_conversation(**kwargs: Any) -> Any:
            result = await resolve_direct_conversation(**kwargs)
            resolved[result.conversation.id] = result.conversation
            return result

        from agentflow_core.app import sub_agent_start_service

        monkeypatch.setattr(sub_agent_start_service, "hold_root_turn", owned_root_turn)
        monkeypatch.setattr(sub_agent_start_service, "bind_root_turn", unbound_root_turn)
        monkeypatch.setattr(direct_mod, "resolve_or_create_conversation", remember_direct_conversation)
        monkeypatch.setattr(sub_agent_start_service, "reload_chat_conversation_for_turn", reload_resolved_conversation)


@contextlib.asynccontextmanager
async def running_root_turn(user_id: str, *, agent_id: str | None = None) -> AsyncIterator[SimpleNamespace]:
    """A new conversation with one run under its real root lease, so generated parts may be written to it."""
    conversation = await ConversationService.create_conversation(
        owner_user_id=user_id, agent_id=agent_id, title="Running root turn"
    )
    call_id = f"root_{uuid.uuid4().hex}"
    run = await ConversationService.create_run(
        conversation_id=conversation.id, root_call_id=call_id, message_id=None, user_id=user_id
    )
    async with hold_root_turn(tenant_id=get_current_tenant(), conversation_id=conversation.id, run_id=run.id) as lease:
        with bind_root_turn(lease):
            yield SimpleNamespace(
                conversation_id=conversation.id, call_id=call_id, root_call_id=call_id, run_id=run.id, user_id=user_id
            )
