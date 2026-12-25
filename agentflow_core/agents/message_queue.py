"""Queue a durable agent message and start the worker after commit."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Literal, TypedDict

from agentflow_core.agents.message_delivery import AgentMessageDelivery, _require_recipient
from agentflow_core.batch.dispatch import process_async_job
from agentflow_core.batch.job_store import create_job_in_session, parse_job_metadata
from agentflow_core.batch.wake_throttle import (
    conversation_wake_budget,
    increment_conversation_wake_count_in_session,
)
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.connection import tenant_write_scope
from agentflow_core.database.response_write_fences import fence_generated_writer_in_session
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
from agentflow_core.execution.runtime_context import ToolRuntimeContext
from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from agentflow_core.job_admission import JobMetadata
from agentflow_core.observability.usage_context import get_agent_name
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.validation import require_trimmed_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
AGENT_MESSAGE_OPERATION = "agent_message_wake"


class AgentMessageReceipt(TypedDict):
    status: Literal["queued", "delivered"]
    delivery_id: str
    conversation_id: str


async def queue_agent_message(
    *, conversation_id: str, message: str, runtime: ToolRuntimeContext, session: AsyncSession | None = None
) -> AgentMessageReceipt:
    """Publish one update per source tool call; the ordinary batch worker owns recovery and delivery.

    A caller-provided ``session`` joins the caller's open transaction: the job and its wake count commit with the
    caller, and the low-latency dispatch is not started here. The batch worker picks up the queued job.
    """
    if runtime.client.eval_environment is not None:
        raise ToolError(
            "Conversation delivery is unavailable in fixture evaluations. Use parent or task recipients "
            "inside the evaluation chat.",
            tool_name="message_agent",
            error_type="EVAL_ENVIRONMENT_TOOL_UNAVAILABLE",
            is_retryable=False,
        )
    user_id = require_trimmed_str(runtime.identity.user_id, "user_id")
    tenant_id = require_trimmed_str(runtime.identity.tenant_id, "tenant_id")
    source_conversation_id = require_trimmed_str(runtime.conversation.conversation_id, "source conversation")
    source_root_call_id = require_trimmed_str(runtime.execution.root_call_id, "source root call")
    chain_id = runtime.client.agent_message_chain_id
    if chain_id is None:
        if runtime.client.origin_type == "agent_message":
            raise ValueError("A received agent update must retain its causal wake budget")
        chain_id = source_root_call_id
    request = AgentMessageDelivery(
        conversation_id=conversation_id,
        agent_id=await _require_recipient(conversation_id, user_id),
        source_conversation_id=source_conversation_id,
        source_agent_id=require_trimmed_str(runtime.identity.agent_id, "source agent"),
        source_agent_name=require_trimmed_str(get_agent_name(), "source agent name"),
        source_call_id=runtime.execution.call_id,
        source_root_call_id=source_root_call_id,
        source_task_id=runtime.execution.background_task_id,
        wake_chain_id=chain_id,
        message=message,
    )
    job_id = (
        "agent_message_"
        + hashlib.sha256(f"{source_conversation_id}\0{runtime.execution.call_id}".encode()).hexdigest()[:32]
    )
    budget = capture_current_runtime_budget_context_payload()
    principal = get_auth_principal()
    if principal is None:
        raise ValueError("Agent messages require an authenticated principal")
    overlay = RuntimeModelPolicyOverlay.from_payload(principal.runtime_model_policy_overlay)
    scope = capture_current_runtime_scope_snapshot()
    delivery_status: Literal["queued", "delivered"] = "queued"
    async with tenant_write_scope(session) as write_session:
        await fence_generated_writer_in_session(
            write_session,
            source_conversation_id,
            call_id=runtime.execution.call_id,
            root_call_id=runtime.execution.root_call_id,
            parent_call_id=runtime.execution.parent_call_id,
            required=True,
        )
        existing = await create_job_in_session(
            write_session,
            job_id=job_id,
            user_id=user_id,
            items=[{}],
            metadata=JobMetadata(
                operation=AGENT_MESSAGE_OPERATION,
                config=request.model_dump(exclude_none=True),
                idempotency_key=job_id,
                budget_context=budget,
                model_policy_overlay=overlay,
                runtime_scope_snapshot=scope,
            ),
        )
        if existing is not None:
            if existing["created_by_user_id"] != user_id or parse_job_metadata(existing)[
                "config"
            ] != request.model_dump(exclude_none=True):
                raise ValueError("Agent message conflicts with its persisted source call")
            if existing["status"] == "completed":
                delivery_status = "delivered"
            elif existing["status"] in {"failed", "cancelled"}:
                raise ToolError(
                    f"Delivery {job_id} is {existing['status']}; no new message was queued.",
                    tool_name="message_agent",
                    error_type="AGENT_MESSAGE_NOT_DELIVERED",
                    is_retryable=False,
                )
            elif existing["status"] not in {"queued", "processing"}:
                raise ValueError("Unexpected saved agent-message status")
        else:
            count = await increment_conversation_wake_count_in_session(
                write_session, conversation_id=conversation_id, chain_id=request.wake_chain_id
            )
            if count > conversation_wake_budget():
                raise ToolError(
                    "This sequence of agent updates has reached its wake limit. No update was sent.",
                    tool_name="message_agent",
                    error_type="AGENT_MESSAGE_BUDGET_EXCEEDED",
                    is_retryable=False,
                )
    # Queued rows remain recoverable if this low-latency dispatch is lost.
    payload = {
        **request.model_dump(exclude_none=True),
        "operation": AGENT_MESSAGE_OPERATION,
        "budget_context": budget,
        "model_policy_overlay": overlay.to_payload() if overlay is not None else None,
        "runtime_scope_snapshot": scope.to_payload() if scope is not None else None,
    }
    if session is None and (existing is None or existing["status"] == "queued"):
        fire_and_forget(
            process_async_job(job_id, request_payload=payload, tenant_id=tenant_id, user_id=user_id),
            description="agent_message.dispatch",
        )
    return {"status": delivery_status, "delivery_id": job_id, "conversation_id": conversation_id}
