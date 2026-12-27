# pyright: reportArgumentType=false
"""Dispatch queued agent jobs and run internal wakes and follow-ups."""

from __future__ import annotations

import contextlib
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.agent_registry_errors import AgentRegistryUnavailable
from agentflow_core.agent_request_options import validate_selected_tools
from agentflow_core.agents import (
    artifact_follow_up,
)
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.background_delivery import process_background_follow_up_job
from agentflow_core.agents.background_run_guard import BackgroundRunInFlightError
from agentflow_core.agents.child_message_wake_jobs import CHILD_MESSAGE_WAKE_OPERATION, process_child_message_wake_job
from agentflow_core.agents.integration_connected_follow_up import trigger_integration_connected_follow_up
from agentflow_core.agents.message_delivery import AgentMessageDelivery, process_agent_message_job
from agentflow_core.agents.question_answer_follow_up import (
    QUESTION_ANSWER_FOLLOW_UP_OPERATION,
    trigger_question_answer_follow_up,
)
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.artifacts.follow_up import (
    ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
    ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY,
)
from agentflow_core.batch import internal_wake_jobs
from agentflow_core.batch.async_job_payloads import (
    _delegated_started_at_from_payload,
    _normalize_async_job_raw_args,
    _normalize_background_timeout_seconds,
    _nullable_bool_from_payload,
    _optional_bool_from_payload,
    _require_async_job_internal_auth,
    _require_async_job_internal_auth_marker,
    _require_async_tool_policy,
    _runtime_context_payload,
)
from agentflow_core.batch.job_store import (
    get_status,
)
from agentflow_core.batch.payloads import AsyncJobTarget
from agentflow_core.batch.subtree_cancellation_job import process_subtree_cancellation_job
from agentflow_core.context.tool_context import (
    apply_tool_approval_policy,
    build_internal_proxy_principal,
    clear_context,
    set_full_context,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import ConversationData
from agentflow_core.database.connection import (
    get_current_tenant,
    validate_tenant_name,
)
from agentflow_core.database.job_control.job_claim import (
    BatchJobOwnership,
)
from agentflow_core.database.job_control.job_identity import (
    BACKGROUND_FOLLOW_UP_OPERATION,
    SUBTREE_CANCELLATION_OPERATION,
)
from agentflow_core.evals.context import job_setup_scope
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.model_policy_snapshot import (
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from agentflow_core.execution.runtime_budget_snapshot import require_runtime_budget_context
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.execution.runtime_scope_snapshot import require_runtime_scope_snapshot
from agentflow_core.execution.tool_runtime import ToolRuntimeSnapshot
from agentflow_core.execution_contract import (
    ExecutionType,
)
from agentflow_core.integrations.action_completion import INTEGRATION_CONNECTED_FOLLOW_UP_OPERATION
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.observability.usage_context import set_agent_name
from agentflow_core.plugins.knowledge_scope import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY, KnowledgeBaseScopeProjection
from agentflow_core.utils.validation import require_trimmed_str
from agentflow_core.workers.background_execution import process_sub_agent_job, process_tool_job

logger = get_logger()


def _get_async_job_agent_registry() -> Any:

    tenant_key = get_current_tenant()
    if not tenant_key:
        raise AgentRegistryUnavailable(
            "Async job agent registry requires tenant context.",
            operation="get_async_job_agent_registry",
        )
    validate_tenant_name(tenant_key)

    try:
        return shared_registry.get_agent_registry()
    except RuntimeError as exc:
        raise AgentRegistryUnavailable(
            "Async job agent registry is not initialized.",
            tenant_key=tenant_key,
            operation="get_async_job_agent_registry",
        ) from exc


async def _load_async_job_parent_agent(agent_id: str) -> Any:

    operation = "get_agent_by_id"
    fallback_reason = "registry_unavailable"
    registry_details: dict[str, str] = {"operation": operation}
    registry_exception: BaseException | None = None
    try:
        registry = _get_async_job_agent_registry()
        parent_agent = await registry.get_agent_by_id(agent_id)
    except AgentRegistryUnavailable as exc:
        registry_exception = exc
        operation = getattr(exc, "operation", None) or "get_agent_by_id"
        registry_details = exc.to_details()
        registry_details["error"] = str(exc)
    except SQLAlchemyError as exc:
        raise AgentRegistryUnavailable(
            "Async job registry lookup failed with database error.",
            tenant_key=get_current_tenant(),
            operation="get_agent_by_id",
            agent_id=agent_id,
        ) from exc
    else:
        if parent_agent is not None:
            return parent_agent
        fallback_reason = "registry_miss"
        registry_details["error"] = "registry returned no agent"

    logger.warning(
        "Async job registry lookup unavailable; falling back to direct agent factory build",
        data={"agent_id": agent_id, **registry_details},
        event="async_job.registry_lookup_unavailable",
    )

    try:
        fallback_agent = await AgentFactory.create_from_db(agent_id)
    except SQLAlchemyError as exc:
        raise AgentRegistryUnavailable(
            "Async job fallback agent build failed.",
            tenant_key=get_current_tenant(),
            operation="create_from_db",
            agent_id=agent_id,
        ) from exc
    if fallback_agent is None:
        message = f"Async job parent agent '{agent_id}' could not be loaded by registry or fallback factory."
        if registry_exception is not None:
            raise AgentRegistryUnavailable(
                message,
                tenant_key=get_current_tenant(),
                operation=operation,
                agent_id=agent_id,
            ) from registry_exception
        raise AgentRegistryUnavailable(
            message,
            tenant_key=get_current_tenant(),
            operation="create_from_db",
            agent_id=agent_id,
        )
    safe_increment(
        "batch.async_job.agent_registry_fallback",
        tags=[f"operation:{operation}", f"reason:{fallback_reason}"],
    )
    return fallback_agent


async def _dispatch_internal_async_operation(
    operation: str, *, job_id: str, request_payload: dict[str, Any], tenant_id: str, user_id: str
) -> bool:
    """Run an internal message-wake or subtree-cancellation job; ``False`` for tool and sub-agent jobs."""
    if operation == "agent_message_wake":
        overlay = require_runtime_model_policy_overlay(request_payload, owner="agent message job")
        request = AgentMessageDelivery.model_validate(
            {
                key: value
                for key, value in request_payload.items()
                if key not in {"operation", "model_policy_overlay", "runtime_scope_snapshot", "budget_context"}
            }
        )
        with runtime_model_policy_overlay_scope(overlay):
            await process_agent_message_job(job_id=job_id, request=request, tenant_id=tenant_id, user_id=user_id)
        return True
    if operation == CHILD_MESSAGE_WAKE_OPERATION:
        overlay = require_runtime_model_policy_overlay(request_payload, owner="child-message wake job")
        with runtime_model_policy_overlay_scope(overlay):
            await process_child_message_wake_job(
                job_id=job_id,
                request_payload=request_payload,
                tenant_id=tenant_id,
                user_id=user_id,
            )
        return True
    if operation == SUBTREE_CANCELLATION_OPERATION:
        await process_subtree_cancellation_job(
            job_id=job_id,
            request_payload=request_payload,
            tenant_id=tenant_id,
            user_id=user_id,
        )
        return True
    return False


async def _dispatch_sub_agent_async_job(
    *,
    job_id: str,
    request_payload: dict[str, Any],
    parent_agent: Any,
    parent_agent_id: Any,
    expected_relationship_fingerprints: Any,
    tool_call_id: str,
    tool_name: str,
    raw_args: str,
    conversation_id: str | None,
    parent_call_id: str,
    root_call_id: str | None,
    timeout_seconds: float,
) -> None:
    """Validate a persisted ``sub_agent_async`` job against its parent agent and run it."""
    overlay = require_runtime_model_policy_overlay(request_payload, owner="sub-agent job")
    request_context = RuntimeContext.from_payload(_runtime_context_payload(request_payload.get("request_context")))
    approval_config_payload = request_payload.get("approval_config")
    approval_config = (
        ApprovalConfig.model_validate(approval_config_payload) if approval_config_payload is not None else None
    )
    entry = parent_agent.tool_manager.get_tool(tool_name)
    if entry is None or entry.role != ExecutionType.SUB_AGENT:
        raise ValueError(f"Sub-agent '{tool_name}' not found on parent agent '{parent_agent.name}'")
    sub_agent = entry
    if "continued_from_task_id" in request_payload:
        approval_config = apply_tool_approval_policy(
            tool_name,
            parent_agent.tool_manager.get_effective_approval_config(tool_name),
            policy=request_payload["continuation_approval_policy"],
            declared_approval_config=sub_agent.approval_config,
        )
    scoped_history = request_payload.get("scoped_history")
    if scoped_history is None:
        scoped_history = []
    if not isinstance(scoped_history, list):
        raise ValueError("scoped_history must be a list when provided")
    sub_agent_guard_kwargs: dict[str, Any] = {}
    if parent_agent_id is not None:
        sub_agent_guard_kwargs = {
            "parent_agent_id": parent_agent_id,
            "expected_relationship_fingerprints": expected_relationship_fingerprints,
        }
    depth = request_payload.get("depth")
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
        raise ValueError(
            "sub_agent_async job requires an integer 'depth' >= 1 — a delegated "
            "sub-agent never runs at the conversation-root position (depth 0)"
        )
    with runtime_model_policy_overlay_scope(overlay):
        await process_sub_agent_job(
            job_id=job_id,
            sub_agent=sub_agent,
            raw_args=raw_args,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            conversation_id=conversation_id,
            message_id=request_payload.get("message_id"),
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            scoped_history=scoped_history,
            selected_tools=validate_selected_tools(request_payload.get("selected_tools")),
            depth=depth,
            initial_seq=request_payload.get("initial_seq"),
            seq_block_end=request_payload.get("seq_block_end"),
            temperature=request_payload.get("temperature"),
            max_tokens=request_payload.get("max_tokens"),
            top_p=request_payload.get("top_p"),
            frequency_penalty=request_payload.get("frequency_penalty"),
            presence_penalty=request_payload.get("presence_penalty"),
            include_reasoning=(
                _optional_bool_from_payload(request_payload["include_reasoning"], "include_reasoning")
                if request_payload.get("include_reasoning") is not None
                else None
            ),
            show_reasoning=_nullable_bool_from_payload(request_payload.get("show_reasoning"), "show_reasoning"),
            voice=request_payload.get("voice"),
            style=request_payload.get("style"),
            verbosity=request_payload.get("verbosity"),
            skip_initial_pending_injection_check=_optional_bool_from_payload(
                request_payload.get("skip_initial_pending_injection_check"),
                "skip_initial_pending_injection_check",
            ),
            continuation_message=request_payload.get("continuation_message"),
            user_turn_started_at=_delegated_started_at_from_payload(request_payload.get("user_turn_started_at")),
            persist_trace_phases=_optional_bool_from_payload(
                request_payload.get("persist_trace_phases"),
                "persist_trace_phases",
            ),
            request_context=request_context,
            approval_config=approval_config,
            approval_wait_id=request_payload.get("approval_wait_id"),
            timeout_seconds=timeout_seconds,
            **sub_agent_guard_kwargs,
        )


async def _dispatch_tool_async_job(
    *,
    job_id: str,
    request_payload: dict[str, Any],
    parent_agent: Any,
    tool_assignment_agent_id: Any,
    expected_tool_fingerprints: Any,
    tool_call_id: str,
    tool_name: str,
    raw_args: str,
    conversation_id: str | None,
    parent_call_id: str,
    root_call_id: str | None,
    timeout_seconds: float,
) -> None:
    """Validate a persisted ``tool_async`` job against its parent agent's tool policy and run it."""
    overlay = require_runtime_model_policy_overlay(request_payload, owner="tool job")
    executing_agent_id = request_payload.get("executing_agent_id")
    if executing_agent_id is not None:
        executing_agent_id = require_trimmed_str(executing_agent_id, "executing_agent_id")
    runtime_snapshot = ToolRuntimeSnapshot.from_payload(request_payload.get("tool_runtime"))
    tool_obj = parent_agent.tool_manager.get_tool(tool_name)
    if tool_obj is None:
        raise ValueError(f"Tool '{tool_name}' not found on parent agent '{parent_agent.name}'")
    _require_async_tool_policy(request_payload=request_payload, tool_obj=tool_obj, tool_name=tool_name)
    has_approval_override = parent_agent.tool_manager.has_approval_override(tool_name)
    tool_guard_kwargs: dict[str, Any] = {}
    if tool_assignment_agent_id is not None:
        tool_guard_kwargs = {
            "tool_assignment_agent_id": tool_assignment_agent_id,
            "expected_tool_fingerprints": expected_tool_fingerprints,
        }
    with runtime_model_policy_overlay_scope(overlay):
        await process_tool_job(
            job_id=job_id,
            tool_obj=tool_obj,
            executing_agent_id=executing_agent_id,
            raw_args=raw_args,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            conversation_id=conversation_id,
            message_id=request_payload.get("message_id"),
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            persist_trace_phases=_optional_bool_from_payload(
                request_payload.get("persist_trace_phases"),
                "persist_trace_phases",
            ),
            runtime_snapshot=runtime_snapshot,
            approval_config_override=(
                parent_agent.tool_manager.get_approval_override(tool_name) if has_approval_override else None
            ),
            has_approval_config_override=has_approval_override,
            locked_arguments=parent_agent.tool_manager.get_locked_arguments(tool_name),
            filled_arguments=request_payload.get("filled_arguments"),
            timeout_seconds=timeout_seconds,
            **tool_guard_kwargs,
        )


async def _resolve_async_job_target(
    operation: str, request_payload: dict[str, Any]
) -> tuple[ConversationData | None, str | None, str | None]:
    """Resolve the job's conversation (when loaded), conversation id and the agent it runs as."""
    conversation: ConversationData | None = None
    if operation == SUBTREE_CANCELLATION_OPERATION:
        # Retained cancellations drain recorded work even after the agent is deleted.
        conversation_id = request_payload.get("conversation_id")
        resolved_agent_id = None
    else:
        target = AsyncJobTarget(
            agent_id=request_payload.get("agent_id"), conversation_id=request_payload.get("conversation_id")
        )
        conversation_id, agent_id = target.conversation_id, target.agent_id
        if agent_id is not None:
            resolved_agent_id = agent_id
        else:
            # The shared target contract requires at least one identity.
            assert conversation_id is not None
            conversation = await ConversationService.get_conversation(conversation_id)
            if not conversation or not conversation.agent_id:
                raise ValueError(
                    f"Conversation '{conversation_id}' is missing an agent_id required for async job dispatch."
                )
            resolved_agent_id = conversation.agent_id
    return conversation, conversation_id, resolved_agent_id


async def process_async_job(
    job_id: str,
    *,
    request_payload: dict[str, Any],
    tenant_id: str | None,
    user_id: str | None,
) -> None:
    """Dispatch a persisted async tool/sub-agent job from worker state."""
    current_job = await get_status(job_id)
    current_status = str(current_job.get("status") or "") if current_job else ""
    if current_status != "queued":
        logger.info(
            "Skipping async job because it is no longer queued",
            data={"job_id": job_id, "tenant_id": tenant_id, "status": current_status or "missing"},
        )
        return

    operation = require_trimmed_str(request_payload.get("operation"), "operation")
    if operation == BACKGROUND_FOLLOW_UP_OPERATION:
        await process_background_follow_up_job(
            job_id=job_id,
            request_payload=request_payload,
            tenant_id=tenant_id,
        )
        return
    if operation in {
        CHILD_MESSAGE_WAKE_OPERATION,
        "agent_message_wake",
        SUBTREE_CANCELLATION_OPERATION,
    }:
        _require_async_job_internal_auth_marker(request_payload)
    else:
        _require_async_job_internal_auth(request_payload)
    conversation, conversation_id, resolved_agent_id = await _resolve_async_job_target(operation, request_payload)

    resolved_tenant_id = require_trimmed_str(tenant_id, "tenant_id")
    resolved_user_id = require_trimmed_str(user_id, "user_id")
    budget_context = (
        None
        if operation == SUBTREE_CANCELLATION_OPERATION
        else require_runtime_budget_context(request_payload, owner=f"{operation} job")
    )
    runtime_scope_snapshot = (
        None
        if operation == SUBTREE_CANCELLATION_OPERATION
        else require_runtime_scope_snapshot(request_payload, owner=f"{operation} job")
    )
    set_full_context(
        bearer_token=None,
        agent_id=resolved_agent_id,
        auth_principal=build_internal_proxy_principal(
            tenant_id=resolved_tenant_id,
            user_id=resolved_user_id,
            runtime_budget_context=budget_context,
            runtime_scope_snapshot=runtime_scope_snapshot,
        ),
    )
    partition_binding = contextlib.ExitStack()
    try:
        # Queued work runs as an internal principal with no request scope. Keep it in the
        # durable partition of the conversation that queued it, as the originating chat was.
        if conversation is None and conversation_id is not None:
            conversation = await ConversationService.get_conversation(conversation_id)
        if conversation is not None:
            partition_binding.enter_context(
                bound_scope_partition(conversation.scope_partition_key, creation_scope=conversation.creation_scope)
            )
        if await _dispatch_internal_async_operation(
            operation,
            job_id=job_id,
            request_payload=request_payload,
            tenant_id=resolved_tenant_id,
            user_id=resolved_user_id,
        ):
            return
        partition_binding.enter_context(job_setup_scope(request_payload.get("proposed_setup")))
        parent_agent = await _load_async_job_parent_agent(resolved_agent_id)
        set_agent_name(parent_agent.name)
        expected_tool_fingerprints = getattr(parent_agent, "_active_tool_policy_fingerprints", None)
        parent_agent_id = getattr(parent_agent, "_db_agent_id", None)
        tool_assignment_agent_id = getattr(parent_agent, "_tool_assignment_agent_id", None) or parent_agent_id
        expected_relationship_fingerprints = getattr(parent_agent, "_active_sub_agent_fingerprints", None)
        tool_call_id = require_trimmed_str(request_payload.get("tool_call_id"), "tool_call_id")
        tool_name = require_trimmed_str(request_payload.get("tool_name"), "tool_name")
        raw_args = _normalize_async_job_raw_args(request_payload.get("raw_args"), operation=operation)
        parent_call_id = require_trimmed_str(request_payload.get("parent_call_id"), "parent_call_id")
        root_call_id_raw = request_payload.get("root_call_id")
        root_call_id = require_trimmed_str(root_call_id_raw, "root_call_id") if root_call_id_raw is not None else None
        timeout_seconds = _normalize_background_timeout_seconds(request_payload.get("timeout_seconds"))
        if operation == "sub_agent_async":
            await _dispatch_sub_agent_async_job(
                job_id=job_id,
                request_payload=request_payload,
                parent_agent=parent_agent,
                parent_agent_id=parent_agent_id,
                expected_relationship_fingerprints=expected_relationship_fingerprints,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                raw_args=raw_args,
                conversation_id=conversation_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                timeout_seconds=timeout_seconds,
            )
            return

        if operation == "tool_async":
            await _dispatch_tool_async_job(
                job_id=job_id,
                request_payload=request_payload,
                parent_agent=parent_agent,
                tool_assignment_agent_id=tool_assignment_agent_id,
                expected_tool_fingerprints=expected_tool_fingerprints,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                raw_args=raw_args,
                conversation_id=conversation_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                timeout_seconds=timeout_seconds,
            )
            return

        raise ValueError(f"Unsupported async operation '{operation}'")
    finally:
        partition_binding.close()
        clear_context()


async def process_action_follow_up_job(
    job_id: str,
    *,
    request_payload: dict[str, Any],
    tenant_id: str | None,
    user_id: str | None,
) -> None:
    """Run a persisted hidden root follow-up (artifact action or question answer)."""

    model_policy_overlay = require_runtime_model_policy_overlay(
        request_payload,
        owner="artifact or question follow-up job",
    )
    budget_context = require_runtime_budget_context(request_payload, owner="artifact or question follow-up job")
    runtime_scope_snapshot = require_runtime_scope_snapshot(request_payload, owner="artifact or question follow-up job")

    resolved_tenant_id = require_trimmed_str(tenant_id, "tenant_id")
    resolved_user_id = require_trimmed_str(user_id, "user_id")

    async def work(_ownership: BatchJobOwnership) -> str:
        try:
            set_full_context(
                bearer_token=None,
                auth_principal=build_internal_proxy_principal(
                    tenant_id=resolved_tenant_id,
                    user_id=resolved_user_id,
                    runtime_budget_context=budget_context,
                    runtime_scope_snapshot=runtime_scope_snapshot,
                ),
            )
            operation = require_trimmed_str(request_payload.get("operation"), "operation")
            if operation == ARTIFACT_ACTION_FOLLOW_UP_OPERATION:
                summary = request_payload.get("summary")
                if not isinstance(summary, dict):
                    raise ValueError("summary must be a JSON object")
                raw_knowledge_base_scope = request_payload.get(KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY)
                knowledge_base_scope = (
                    KnowledgeBaseScopeProjection.from_payload(raw_knowledge_base_scope)
                    if raw_knowledge_base_scope is not None
                    else None
                )
                with runtime_model_policy_overlay_scope(model_policy_overlay):
                    await artifact_follow_up.trigger_artifact_action_follow_up(
                        conversation_id=require_trimmed_str(request_payload.get("conversation_id"), "conversation_id"),
                        artifact_id=require_trimmed_str(request_payload.get("artifact_id"), "artifact_id"),
                        artifact_type=require_trimmed_str(request_payload.get("artifact_type"), "artifact_type"),
                        label=require_trimmed_str(request_payload.get("label"), "label"),
                        action_name=require_trimmed_str(request_payload.get("action_name"), "action_name"),
                        event_id=require_trimmed_str(request_payload.get("event_id"), "event_id"),
                        artifact_action_part_id=require_trimmed_str(
                            request_payload.get(ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY),
                            ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY,
                        ),
                        summary=summary,
                        seed_part_id=require_trimmed_str(request_payload.get("seed_part_id"), "seed_part_id"),
                        knowledge_base_scope=knowledge_base_scope,
                    )
            elif operation == INTEGRATION_CONNECTED_FOLLOW_UP_OPERATION:
                with runtime_model_policy_overlay_scope(model_policy_overlay):
                    await trigger_integration_connected_follow_up(
                        conversation_id=require_trimmed_str(request_payload.get("conversation_id"), "conversation_id"),
                        request_id=require_trimmed_str(request_payload.get("request_id"), "request_id"),
                    )
            elif operation == QUESTION_ANSWER_FOLLOW_UP_OPERATION:
                with runtime_model_policy_overlay_scope(model_policy_overlay):
                    await trigger_question_answer_follow_up(
                        conversation_id=require_trimmed_str(request_payload.get("conversation_id"), "conversation_id"),
                        request_id=require_trimmed_str(request_payload.get("request_id"), "request_id"),
                    )
            else:
                raise ValueError(f"Unsupported root follow-up operation {operation!r}")
            return "completed"
        except BackgroundRunInFlightError as exc:
            raise BackgroundTurnDeferred(str(exc)) from exc
        finally:
            clear_context()

    await internal_wake_jobs.run_internal_wake_job(
        job_id=job_id,
        tenant_id=resolved_tenant_id,
        user_id=resolved_user_id,
        role="artifact_action",
        work=work,
        defer_seconds=30,
        max_attempts=1,
    )


__all__ = [
    "process_async_job",
    "process_action_follow_up_job",
]
