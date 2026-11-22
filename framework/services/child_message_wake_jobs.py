"""Durable child-to-parent message wakes.

A child's saved message part is the only content source: outbox intents and
wake jobs carry its id and read the text back. The parent turn runs as a
background root turn whose seed is a child-notice receipt.
"""

from __future__ import annotations

import hashlib
from html import escape as html_escape
from typing import Any

from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncSession

from framework.batch.background_follow_up import owned_background_source
from framework.batch.job_store import BatchJobOwnership, JobMetadata, create_job_in_session, parse_job_metadata
from framework.budget.context import BudgetContext
from framework.database.migration_models import ConversationPart
from framework.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from framework.knowledge.scope_policy import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY, KnowledgeBaseScopeProjection
from framework.logging.enhanced_logger import get_logger
from framework.utils.validation import require_non_empty_str

CHILD_MESSAGE_WAKE_OPERATION = "child_message_wake"
_SUB_AGENT_MESSAGING_TOOL = "message_sub_agent"
logger = get_logger()


def _exact(value: Any, field: str) -> str:
    resolved = require_non_empty_str(value, field)
    if resolved != resolved.strip():
        raise ValueError(f"{field} must not contain surrounding whitespace")
    return resolved


def child_message_wake_job_id(*, child_job_id: str, message_part_id: str) -> str:
    digest = hashlib.sha256(f"{child_job_id}|{message_part_id}".encode()).hexdigest()
    return f"child_message_wake_{digest[:32]}"


def child_message_wake_seed_part_id(job_id: str, seq: int) -> str:
    """Deterministic notice ID; receipt persistence alone does not prove parent execution."""
    return f"msg_childmsg_{job_id}_{seq}"


async def resolve_child_message_part_id(payload: dict[str, Any]) -> str:
    """Return the saved message id; intents persisted before part ids are resolved by (child call, seq)."""
    if "message_part_id" in payload:
        return _exact(payload["message_part_id"], "message_part_id")
    seq = payload.get("seq")
    if type(seq) is not int or seq < 0:
        raise ValueError("A child-message wake without message_part_id requires its non-negative seq")
    from framework.database.connection import get_async_session

    async with get_async_session() as session:
        part_id = await session.scalar(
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
    completion_review: Any = None,
) -> dict[str, Any]:
    """The exact wake request; ``knowledge_base_scope`` is the child's KB authority payload, when it had one."""
    request = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": _exact(conversation_id, "conversation_id"),
        "child_job_id": _exact(child_job_id, "child_job_id"),
        "message_part_id": _exact(message_part_id, "message_part_id"),
    }
    if knowledge_base_scope is not None:
        request[KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY] = KnowledgeBaseScopeProjection.from_payload(
            knowledge_base_scope
        ).to_payload()
    if completion_review is not None:
        if (
            not isinstance(completion_review, dict)
            or set(completion_review) != {"proposal_part_id"}
            or completion_review.get("proposal_part_id") != request["message_part_id"]
        ):
            raise ValueError("Completion-review wake must identify its exact saved proposal part")
        request["completion_review"] = {"proposal_part_id": request["message_part_id"]}
    return request


async def enqueue_child_message_wake_job(
    session: Any,
    *,
    tenant_id: str,
    user_id: str,
    request: dict[str, Any],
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
            tenant_id=tenant_id,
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


async def _conversation_root_agent_has_tool(agent_id: str, tool_name: str) -> bool:
    """Whether the root agent can call ``tool_name``, resolved like its prompt blocks."""
    from framework.database.connection import get_database
    from framework.registry import tool_registry

    db = await get_database()
    agent_data = await db.get_agent(agent_id)
    if not agent_data:
        return False
    effective_tools = await tool_registry.get_effective_tools_for_agent(agent_data.name)
    return any(tool.name == tool_name for tool in effective_tools)


async def _wake_source_in_session(
    session: AsyncSession, request: dict[str, Any], *, tenant_id: str, user_id: str
) -> tuple[Row[Any], Row[Any]]:
    from framework.batch.subtree_cancellation import require_background_source_not_stopped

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
        or metadata.get("tenant_id") != tenant_id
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
    review = request.get("completion_review")
    if review is not None:
        review_state = metadata.get("completion_review")
        if (
            config.get("completion_mode") != "parent_review"
            or not isinstance(review, dict)
            or review != {"proposal_part_id": part.id}
            or not isinstance(review_state, dict)
            or review_state.get("phase") != "awaiting_review"
            or review_state.get("proposal_part_id") != part.id
        ):
            raise PermissionError("Completion-review wake does not match its current saved proposal")
    return source, part


async def _load_wake_source(
    ownership: BatchJobOwnership, request: dict[str, Any], *, tenant_id: str, user_id: str
) -> tuple[Any, Any]:
    """Match Stop's source-run then delivery-claim order before fencing the new root."""
    from framework.batch.job_store import lock_processing_claim_in_session
    from framework.database.connection import get_async_session
    from framework.services.conversation_root_turn_service import fence_current_root_turn

    async with get_async_session() as session, session.begin():
        source = await _wake_source_in_session(session, request, tenant_id=tenant_id, user_id=user_id)
        await lock_processing_claim_in_session(session, ownership)
        await fence_current_root_turn(session, request["conversation_id"])
        return source


async def _persist_child_message_receipt(
    ownership: BatchJobOwnership, request: dict[str, Any], *, tenant_id: str, user_id: str, sender: str
) -> bool:
    """A waiting active root can read its child's message before the wake owns a turn."""
    from framework.batch.job_store import lock_processing_claim_in_session
    from framework.database.connection import get_async_session
    from framework.services.child_notice_receipts import child_notice_metadata, persist_child_notice_in_session
    from framework.services.conversation_root_turn_service import fence_current_root_turn
    from framework.streaming.conversation_stream_notifications import notify_conversation_stream_changed
    from framework.utils.kwargs_utils import build_call_id

    conversation_id = request["conversation_id"]
    async with get_async_session() as session, session.begin():
        source, part = await _wake_source_in_session(session, request, tenant_id=tenant_id, user_id=user_id)
        if part.replaced_at is not None:
            return False
        await lock_processing_claim_in_session(session, ownership)
        await fence_current_root_turn(session, conversation_id)
        await persist_child_notice_in_session(
            session,
            conversation_id=conversation_id,
            part_id=child_message_wake_seed_part_id(request["child_job_id"], part.seq),
            root_call_id=build_call_id("agent_childmsg_follow_up"),
            content=child_message_wake_prompt(
                job_id=request["child_job_id"],
                child_call_id=part.call_id,
                sender=sender,
                message=part.content,
                wants_reply=part.extra_metadata.get("message_mode") == "send_and_wait",
                completion_review=request.get("completion_review"),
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
    await notify_conversation_stream_changed(conversation_id, tenant_id=tenant_id)
    return True


def child_message_wake_prompt(
    *,
    job_id: str,
    child_call_id: str,
    sender: str,
    message: str,
    wants_reply: bool,
    completion_review: dict[str, str] | None = None,
) -> str:
    """The receipt body; immutable once saved, so it carries no changing task state."""
    from framework.prompts.system_context import data_provenance_disclosure, named_context_block

    child_message = named_context_block(
        "sub_agent_message",
        data_provenance_disclosure(html_escape(message, quote=False), source="sub-agent message"),
        attrs={"sender": sender, "task_id": job_id, "call_id": child_call_id},
    )
    request = "The sub-agent requested a reply." if wants_reply else "The sub-agent sent a progress message."
    review_instruction = (
        f" This is the exact completion proposal {completion_review['proposal_part_id']}; use message_sub_agent "
        "with completion_review disposition accept or revise."
        if completion_review is not None
        else ""
    )
    return (
        f"{child_message}\n\n{request} "
        "Only surface something to the user's main chat if they need to know it now; otherwise just handle the "
        f"sub-agent without writing to the user timeline.{review_instruction}"
    )


async def _reply_instruction(*, job_id: str, agent_id: str, child_terminal: bool, wants_reply: bool) -> str:
    if child_terminal:
        return (
            "This is a delayed notification from a sub-agent that has already finished. Take the message into "
            "account, but do not attempt to reply to the completed task."
        )
    if not await _conversation_root_agent_has_tool(agent_id, _SUB_AGENT_MESSAGING_TOOL):
        return "You have no sub-agent messaging tool; treat this as a notification."
    if wants_reply:
        return (
            "The sub-agent requested a reply when it sent this message. Call "
            f"message_sub_agent(task_id={job_id!r}, message=...) with your answer or decision if the task still "
            "accepts messages. If it has already finished, treat this as a delayed notification instead of claiming "
            "it remains blocked."
        )
    return (
        "Take it into account. Reply with message_sub_agent(task_id=...) only if the task is still active and "
        "needs guidance."
    )


def manager_child_message_notice(
    *, job_id: str, child_call_id: str, sender: str, message: str, wants_reply: bool
) -> str:
    """The injected notice a waiting manager reads for one of its children's messages."""
    from framework.prompts.system_context import data_provenance_disclosure, named_context_block

    child_message = named_context_block(
        "sub_agent_message",
        data_provenance_disclosure(html_escape(message, quote=False), source="sub-agent message"),
        attrs={"sender": sender, "task_id": job_id, "call_id": child_call_id},
    )
    request = (
        f"The sub-agent requested a reply: answer with message_sub_agent(task_id={job_id!r}, message=...)."
        if wants_reply
        else "The sub-agent sent a progress message; reply with message_sub_agent only if it needs guidance."
    )
    return f"{child_message}\n\n{request}"


async def wake_parent_with_child_message(
    ownership: BatchJobOwnership, request: dict[str, Any], *, tenant_id: str, user_id: str
) -> str:
    """Deliver one saved child message to its waiting manager, else run the root turn; returns the saved status."""
    from framework.batch.delegated_parent import ManagerDelivery, deliver_to_delegated_manager
    from framework.batch.job_store import is_terminal_async_job_status
    from framework.batch.wake_throttle import interim_wake_slot
    from framework.execution.request_preparation import load_follow_up_memory_enabled
    from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
    from framework.prompts.system_context import named_context_block
    from framework.services.conversation_service import ConversationService
    from framework.services.goal_follow_up_context import load_goal_follow_up_context
    from framework.services.root_agent_follow_up_service import trigger_agent_follow_up

    child_job_id = request["child_job_id"]
    conversation_id = request["conversation_id"]
    # Identity for the seed id and the event label; the admitted turn re-validates under its lease.
    part = await ConversationService.get_conversation_part(request["message_part_id"], conversation_id=conversation_id)
    if part is None or type(part.seq) is not int:
        raise ValueError("Child-message wake has no saved message")
    sender = require_non_empty_str((part.extra_metadata or {}).get("sub_agent_name") or "sub-agent", "sender")
    wants_reply = (part.extra_metadata or {}).get("message_mode") == "send_and_wait"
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
        content=manager_child_message_notice(
            job_id=child_job_id,
            child_call_id=part.call_id,
            sender=sender,
            message=part.content,
            wants_reply=wants_reply,
        ),
        message_kind="child_agent_message",
        tenant_id=tenant_id,
        user_id=user_id,
        completion_review=request.get("completion_review"),
    )
    if delivery is ManagerDelivery.DELIVERED:
        return "completed"
    if not await _persist_child_message_receipt(
        ownership, request, tenant_id=tenant_id, user_id=user_id, sender=sender
    ):
        return "skipped"
    raw_scope = request.get(KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY)
    knowledge_base_scope = KnowledgeBaseScopeProjection.from_payload(raw_scope) if raw_scope is not None else None
    state_reminder: str | None = None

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
                memory_enabled=await load_follow_up_memory_enabled(conversation_id, user_id),
            )
        )
        request_context.add_user_prompt_blocks(
            reminders=[named_context_block("child_message_state", require_non_empty_str(state_reminder, "state"))]
        )
        # The woken parent keeps its full toolset so it can answer; reflection stays off.
        return {"enable_reflection": False, "request_context": request_context}

    async def prepare_prompt() -> str | None:
        nonlocal state_reminder
        source, saved = await _load_wake_source(ownership, request, tenant_id=tenant_id, user_id=user_id)
        if saved.replaced_at is not None:
            return None
        state_reminder = await _reply_instruction(
            job_id=child_job_id,
            agent_id=require_non_empty_str(source.conversation_agent_id, "conversation agent"),
            child_terminal=is_terminal_async_job_status(source.status),
            wants_reply=wants_reply,
        )
        return child_message_wake_prompt(
            job_id=child_job_id,
            child_call_id=saved.call_id,
            sender=sender,
            message=saved.content,
            wants_reply=wants_reply,
            completion_review=request.get("completion_review"),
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
    *, job_id: str, request_payload: dict[str, Any], tenant_id: str, user_id: str
) -> None:
    from framework.batch.internal_wake_jobs import run_internal_wake_job

    request = child_message_wake_request(
        conversation_id=request_payload.get("conversation_id"),
        child_job_id=request_payload.get("child_job_id"),
        message_part_id=await resolve_child_message_part_id(request_payload),
        knowledge_base_scope=request_payload.get(KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY),
        completion_review=request_payload.get("completion_review"),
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
