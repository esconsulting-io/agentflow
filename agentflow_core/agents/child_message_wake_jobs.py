"""Durable child-to-parent message wakes.

A child's saved message part is the only content source: outbox intents and
wake jobs carry its id and read the text back. The parent turn runs as a
background root turn whose seed is a child-notice receipt.
"""

from __future__ import annotations

import hashlib
from typing import Any

from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agents.delegated_parent import ManagerDelivery, deliver_to_delegated_manager
from agentflow_core.agents.goal_follow_up_context import load_goal_follow_up_context
from agentflow_core.agents.root_agent_follow_up_service import trigger_agent_follow_up
from agentflow_core.batch.background_follow_up import owned_background_source
from agentflow_core.batch.child_notice_receipts import child_notice_metadata, persist_child_notice_in_session
from agentflow_core.batch.internal_wake_jobs import run_internal_wake_job
from agentflow_core.batch.job_store import create_job_in_session, parse_job_metadata
from agentflow_core.batch.subtree_cancellation import require_background_source_not_stopped
from agentflow_core.batch.wake_throttle import interim_wake_slot
from agentflow_core.context.system_context import data_provenance_disclosure, named_context_block
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.job_control.job_claim import BatchJobOwnership, lock_processing_claim_in_session
from agentflow_core.database.migration_models import ConversationPart
from agentflow_core.database.response_write_fences import fence_current_root_turn
from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.job_admission import JobMetadata
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.plugins.knowledge_scope import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY, KnowledgeBaseScopeProjection
from agentflow_core.settings.run_preferences import load_follow_up_memory_capabilities
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.kwargs_utils import build_call_id
from agentflow_core.utils.validation import require_trimmed_str

CHILD_MESSAGE_WAKE_OPERATION = "child_message_wake"
_SUB_AGENT_MESSAGING_TOOL = "message_agent"
logger = get_logger()


def _exact(value: Any, field: str) -> str:
    resolved = require_trimmed_str(value, field)
    if resolved != resolved.strip():
        raise ValueError(f"{field} must not contain surrounding whitespace")
    return resolved


def child_message_wake_job_id(*, child_job_id: str, message_part_id: str) -> str:
    digest = hashlib.sha256(f"{child_job_id}|{message_part_id}".encode()).hexdigest()
    return f"child_message_wake_{digest[:32]}"


def child_message_wake_seed_part_id(job_id: str, seq: int) -> str:
    """Deterministic notice ID; receipt persistence alone does not prove parent execution."""
    return f"msg_childmsg_{job_id}_{seq}"


async def resolve_child_message_part_id(payload: JsonObject, *, session: AsyncSession | None = None) -> str:
    """Return the saved message id; intents persisted before part ids are resolved by (child call, seq)."""
    if "message_part_id" in payload:
        return _exact(payload["message_part_id"], "message_part_id")
    seq = payload.get("seq")
    if type(seq) is not int or seq < 0:
        raise ValueError("A child-message wake without message_part_id requires its non-negative seq")

    async with tenant_session_scope(session) as read_session:
        part_id = await read_session.scalar(
            select(ConversationPart.id).where(
                ConversationPart.conversation_id == _exact(payload.get("conversation_id"), "conversation_id"),
                ConversationPart.parent_call_id == _exact(payload.get("child_call_id"), "child_call_id"),
                ConversationPart.seq == seq,
                ConversationPart.part_type == "agent_text",
                ConversationPart.extra_metadata.contains({"message_kind": "child_agent_message"}),
            )
        )
    if part_id is None:
        raise ValueError("Child-message wake has no matching saved message")
    return part_id


def child_message_wake_request(
    *,
    conversation_id: Any,
    child_job_id: Any,
    message_part_id: Any,
    knowledge_base_scope: Any = None,
) -> JsonObject:
    """The exact wake request; ``knowledge_base_scope`` is the child's KB authority payload, when it had one."""
    request: JsonObject = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": _exact(conversation_id, "conversation_id"),
        "child_job_id": _exact(child_job_id, "child_job_id"),
        "message_part_id": _exact(message_part_id, "message_part_id"),
    }
    if knowledge_base_scope is not None:
        request[KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY] = KnowledgeBaseScopeProjection.from_payload(
            knowledge_base_scope
        ).to_payload()
    return request


async def enqueue_child_message_wake_job(
    session: Any,
    *,
    user_id: str,
    request: JsonObject,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    runtime_scope_snapshot: RuntimeScopeSnapshot | None,
    budget_context: BudgetContext,
) -> str:
    """Create the long-running parent wake in the outbox claim transaction."""
    job_id = child_message_wake_job_id(child_job_id=request["child_job_id"], message_part_id=request["message_part_id"])
    existing = await create_job_in_session(
        session,
        job_id=job_id,
        user_id=user_id,
        items=[{}],
        metadata=JobMetadata(
            operation=CHILD_MESSAGE_WAKE_OPERATION,
            idempotency_key=f"{CHILD_MESSAGE_WAKE_OPERATION}:{request['child_job_id']}:{request['message_part_id']}",
            config=request,
            budget_context=budget_context.model_dump(mode="json", by_alias=True),
            model_policy_overlay=model_policy_overlay,
            runtime_scope_snapshot=runtime_scope_snapshot,
        ),
    )
    if existing is not None:
        existing_metadata = parse_job_metadata(existing)
        if (
            existing["created_by_user_id"] != user_id
            or existing_metadata.get("config") != request
            or existing_metadata.get("model_policy_overlay")
            != (model_policy_overlay.to_payload() if model_policy_overlay is not None else None)
            or existing_metadata.get("runtime_scope_snapshot")
            != (runtime_scope_snapshot.to_payload() if runtime_scope_snapshot is not None else None)
        ):
            raise ValueError("Child-message wake job conflicts with its durable identity")
    return job_id


async def _wake_source_in_session(
    session: AsyncSession, request: dict[str, Any], *, user_id: str
) -> tuple[Row[Any], Row[Any]]:
    source = (
        await session.execute(owned_background_source(source_job_id=request["child_job_id"], user_id=user_id))
    ).one_or_none()
    part = (
        await session.execute(
            select(
                ConversationPart.id,
                ConversationPart.seq,
                ConversationPart.root_call_id,
                ConversationPart.part_type,
                ConversationPart.call_id,
                ConversationPart.parent_call_id,
                ConversationPart.content,
                ConversationPart.extra_metadata,
                ConversationPart.replaced_at,
            ).where(
                ConversationPart.id == request["message_part_id"],
                ConversationPart.conversation_id == request["conversation_id"],
            )
        )
    ).one_or_none()
    if source is not None:
        await require_background_source_not_stopped(
            session,
            conversation_id=request["conversation_id"],
            root_call_id=source.metadata["config"].get("root_call_id"),
            user_id=user_id,
        )
    if source is None:
        raise PermissionError("Child-message source is no longer owned in an editable conversation")
    metadata = source.metadata
    config = metadata.get("config") if isinstance(metadata, dict) else None
    if (
        not isinstance(config, dict)
        or metadata.get("operation") != "sub_agent_async"
        or config.get("conversation_id") != request["conversation_id"]
    ):
        raise PermissionError("Child-message source does not match its wake")
    child_call_id = config.get("tool_call_id")
    if (
        part is None
        or part.part_type != "agent_text"
        or part.call_id != child_call_id
        or part.parent_call_id != child_call_id
        or part.root_call_id != config["root_call_id"]
        or not isinstance(part.content, str)
        or not part.content.strip()
        or (part.extra_metadata or {}).get("message_kind") != "child_agent_message"
    ):
        raise PermissionError("Child-message wake does not identify its child's saved message")
    return source, part


async def _load_wake_source(
    ownership: BatchJobOwnership,
    request: dict[str, Any],
    *,
    user_id: str,
    session: AsyncSession | None = None,
) -> tuple[Any, Any]:
    """Match Stop's source-run then delivery-claim order before fencing the new root."""
    async with tenant_write_scope(session) as write_session:
        source = await _wake_source_in_session(write_session, request, user_id=user_id)
        await lock_processing_claim_in_session(write_session, ownership)
        await fence_current_root_turn(write_session, request["conversation_id"])
        return source


async def _persist_child_message_receipt(
    ownership: BatchJobOwnership,
    request: dict[str, Any],
    *,
    tenant_id: str,
    user_id: str,
    sender: str,
    session: AsyncSession | None = None,
) -> bool:
    """A waiting active root can read its child's message before the wake owns a turn.

    A caller-provided ``session`` joins the caller's open transaction, which commits the receipt and then notifies
    the conversation stream.
    """
    conversation_id = request["conversation_id"]
    async with tenant_write_scope(session) as write_session:
        source, part = await _wake_source_in_session(write_session, request, user_id=user_id)
        if part.replaced_at is not None:
            return False
        await lock_processing_claim_in_session(write_session, ownership)
        await fence_current_root_turn(write_session, conversation_id)
        await persist_child_notice_in_session(
            write_session,
            conversation_id=conversation_id,
            part_id=child_message_wake_seed_part_id(request["child_job_id"], part.seq),
            root_call_id=build_call_id("agent_childmsg_follow_up"),
            content=child_message_wake_prompt(
                job_id=source.metadata["config"].get("delegation_task_id", request["child_job_id"]),
                child_call_id=part.call_id,
                sender=sender,
                message=part.content,
            ),
            metadata=child_notice_metadata(
                trigger_type="background_sub_agent_message",
                trigger_display=f"{sender} sent a message",
                source={
                    "child_call_id": part.call_id,
                    "task_id": request["child_job_id"],
                    "source_message_part_id": part.id,
                    "fully_hidden": True,
                },
            ),
        )
    if session is None:
        await notify_conversation_stream_changed(conversation_id, tenant_id=tenant_id)
    return True


def child_message_wake_prompt(
    *,
    job_id: str,
    child_call_id: str,
    sender: str,
    message: str,
) -> str:
    """The receipt body; immutable once saved, so it carries no changing task state."""
    child_message = named_context_block(
        "sub_agent_message",
        data_provenance_disclosure(message, source="sub-agent message"),
        attrs={"sender": sender, "task_id": job_id, "call_id": child_call_id},
    )
    request = (
        "Handle this message as part of your conversation with the sender. "
        "Reply when appropriate using "
        f"message_agent(recipient={{'type': 'task', 'task_id': {job_id!r}}}, message=...). "
        "An idle child resumes with its existing history."
    )
    return (
        f"{child_message}\n\n{request} "
        "Only surface something to the user's main chat if they need to know it now; otherwise just handle the "
        "sub-agent without writing to the user timeline."
    )


async def wake_parent_with_child_message(
    ownership: BatchJobOwnership, request: JsonObject, *, tenant_id: str, user_id: str
) -> str:
    """Deliver one saved child message to its waiting manager, else run the root turn; returns the saved status."""

    child_job_id = request["child_job_id"]
    conversation_id = request["conversation_id"]
    # Identity for the seed id and the event label; the admitted turn re-validates under its lease.
    part = await ConversationService.get_conversation_part(request["message_part_id"], conversation_id=conversation_id)
    if part is None or type(part.seq) is not int:
        raise ValueError("Child-message wake has no saved message")
    sender = require_trimmed_str((part.extra_metadata or {}).get("sub_agent_name") or "sub-agent", "sender")
    if part.replaced_at is not None:
        return "skipped"
    if (
        part.part_type != "agent_text"
        or part.call_id is None
        or part.call_id != part.parent_call_id
        or not isinstance(part.content, str)
        or not part.content.strip()
        or (part.extra_metadata or {}).get("message_kind") != "child_agent_message"
    ):
        raise PermissionError("Child-message wake does not identify its child's saved message")
    delivery = await deliver_to_delegated_manager(
        source_job_id=child_job_id,
        source_call_id=part.call_id,
        conversation_id=conversation_id,
        part_id=child_message_wake_seed_part_id(child_job_id, part.seq),
        content=child_message_wake_prompt(
            job_id=part.extra_metadata.get("recipient_task_id", child_job_id),
            child_call_id=part.call_id,
            sender=sender,
            message=part.content,
        ),
        message_kind="child_agent_message",
        tenant_id=tenant_id,
        user_id=user_id,
    )
    if delivery is ManagerDelivery.DELIVERED:
        return "completed"
    if not await _persist_child_message_receipt(
        ownership, request, tenant_id=tenant_id, user_id=user_id, sender=sender
    ):
        return "skipped"
    raw_scope = request.get(KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY)
    knowledge_base_scope = KnowledgeBaseScopeProjection.from_payload(raw_scope) if raw_scope is not None else None
    agent_message_chain_id: str | None = None

    async def prepare_run_kwargs() -> dict[str, Any]:
        # An active goal's context carries the child's KB authority as its fallback.
        goal_context = await load_goal_follow_up_context(
            conversation_id=conversation_id, fallback_knowledge_base_scope=knowledge_base_scope, run_user_id=user_id
        )
        request_context = (
            goal_context.request_context
            if goal_context is not None
            else RuntimeContext(
                agent_invocation_mode=AgentInvocationMode.DIRECT,
                knowledge_base_scope=knowledge_base_scope,
                **await load_follow_up_memory_capabilities(conversation_id, user_id),
            )
        )
        request_context.agent_message_chain_id = agent_message_chain_id
        # The woken parent keeps its full toolset so it can answer.
        return {"request_context": request_context}

    async def prepare_prompt() -> str | None:
        nonlocal agent_message_chain_id
        source, saved = await _load_wake_source(ownership, request, user_id=user_id)
        agent_message_chain_id = RuntimeContext.from_payload(
            source.metadata["config"]["request_context"]
        ).agent_message_chain_id
        if saved.replaced_at is not None:
            return None
        return child_message_wake_prompt(
            job_id=source.metadata["config"].get("delegation_task_id", child_job_id),
            child_call_id=saved.call_id,
            sender=sender,
            message=saved.content,
        )

    follow_up = await trigger_agent_follow_up(
        conversation_id=conversation_id,
        prompt="",
        seed_part_id=child_message_wake_seed_part_id(child_job_id, part.seq),
        trigger_type="background_sub_agent_message",
        trigger_display=f"{sender} sent a message",
        call_id_prefix="agent_childmsg_follow_up",
        # ``fully_hidden`` keeps the interim message out of the main timeline; it
        # renders only in the sub-agent container.
        extra_metadata={
            "child_call_id": part.call_id,
            "task_id": child_job_id,
            "source_message_part_id": part.id,
            "fully_hidden": True,
        },
        run_on_duplicate_seed=False,
        run_on_incomplete_duplicate_seed=True,
        prepare_run_kwargs=prepare_run_kwargs,
        run_user_id=user_id,
        background=True,
        capacity=interim_wake_slot(),
        prepare_prompt=prepare_prompt,
        receipt=True,
    )
    if follow_up.error is not None:
        error = follow_up.error
        raise RuntimeError(f"Parent wake follow-up failed: {error.get('error_type')}: {error.get('error_message')}")
    return "skipped" if follow_up.skipped else "completed"


async def process_child_message_wake_job(
    *, job_id: str, request_payload: JsonObject, tenant_id: str, user_id: str
) -> None:

    request = child_message_wake_request(
        conversation_id=request_payload.get("conversation_id"),
        child_job_id=request_payload.get("child_job_id"),
        message_part_id=await resolve_child_message_part_id(request_payload),
        knowledge_base_scope=request_payload.get(KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY),
    )

    async def work(ownership: BatchJobOwnership) -> str:
        return await wake_parent_with_child_message(ownership, request, tenant_id=tenant_id, user_id=user_id)

    await run_internal_wake_job(
        job_id=job_id, tenant_id=tenant_id, user_id=user_id, role="Child-message wake", work=work
    )


__all__ = [
    "CHILD_MESSAGE_WAKE_OPERATION",
    "child_message_wake_job_id",
    "child_message_wake_request",
    "child_message_wake_seed_part_id",
    "enqueue_child_message_wake_job",
    "process_child_message_wake_job",
    "resolve_child_message_part_id",
    "wake_parent_with_child_message",
]
