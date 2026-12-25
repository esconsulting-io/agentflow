"""Deliver a persisted background completion to its manager or root agent."""

from __future__ import annotations

from typing import Any

from agentflow_core.agents.delegated_parent import ManagerDelivery, deliver_to_delegated_manager
from agentflow_core.agents.goal_follow_up_context import GoalFollowUpContext, load_goal_follow_up_context
from agentflow_core.agents.goal_turn_contract import enforce_goal_turn_contract
from agentflow_core.agents.root_agent_follow_up_service import AgentFollowUpResult, trigger_agent_follow_up
from agentflow_core.batch.background_follow_up import (
    background_completion_prompt,
    background_follow_up_seed_part_id,
    is_cancelled_background_result,
    manager_completion_notice,
)
from agentflow_core.batch.background_follow_up_jobs import (
    BackgroundFollowUpPayload,
    _persist_completion_receipt,
    _validate_completion_source,
)
from agentflow_core.batch.internal_wake_jobs import run_internal_wake_job
from agentflow_core.context.tool_context import build_internal_proxy_principal, clear_context, set_full_context
from agentflow_core.database.job_control.job_claim import (
    BatchJobOwnership,
)
from agentflow_core.execution.model_policy_snapshot import (
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from agentflow_core.execution.runtime_budget_snapshot import require_runtime_budget_context
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.runtime_scope_snapshot import require_runtime_scope_snapshot
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.settings.run_preferences import load_follow_up_memory_capabilities
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import require_trimmed_str

logger = get_logger()


async def deliver_background_completion(
    ownership: BatchJobOwnership, request: BackgroundFollowUpPayload, *, tenant_id: str
) -> str:
    """Continue the root conversation with one background result; returns the saved job status."""
    completion = request.completion
    # A nested child's result goes to its live delegating manager; anything else continues the root.
    delivery = await deliver_to_delegated_manager(
        source_job_id=completion.job_id,
        source_call_id=completion.tool_call_id,
        conversation_id=request.conversation_id,
        part_id=background_follow_up_seed_part_id(completion.job_id),
        content=manager_completion_notice(
            role=completion.role,
            tool_name=completion.tool_name,
            tool_call_id=completion.tool_call_id,
            job_id=completion.job_id,
            result=completion.result,
            success=completion.success,
        ),
        message_kind="background_completion",
        tenant_id=tenant_id,
        user_id=request.user_id,
    )
    if delivery is ManagerDelivery.DELIVERED:
        return "completed"
    if delivery is ManagerDelivery.MANAGER_FINISHED and is_cancelled_background_result(completion.result):
        # The manager's own Stop or terminal state already settled this child.
        return "skipped"
    await _persist_completion_receipt(ownership, request)
    request_context = RuntimeContext.from_payload(request.request_context)
    goal_context: GoalFollowUpContext | None = None

    async def prepare_prompt() -> str:
        config = await _validate_completion_source(ownership, request)
        return background_completion_prompt(
            role=completion.role,
            tool_name=completion.tool_name,
            tool_call_id=completion.tool_call_id,
            job_id=completion.job_id,
            result=completion.result,
            success=completion.success,
            recipient_task_id=config.get("delegation_task_id", completion.job_id),
        )

    async def prepare_run_kwargs() -> dict[str, Any]:
        nonlocal goal_context
        goal_context = await load_goal_follow_up_context(
            conversation_id=request.conversation_id, request_context=request_context, run_user_id=request.user_id
        )
        if goal_context is not None:
            run_context = goal_context.request_context
        else:
            run_context = request_context.copy()
            capabilities = await load_follow_up_memory_capabilities(request.conversation_id, request.user_id)
            run_context.memory_enabled = capabilities["memory_enabled"]
            run_context.chat_search_enabled = capabilities["chat_search_enabled"]
            run_context.memory_policy = None
        return {"request_context": run_context}

    async def enforce_goal_turn(follow_up: AgentFollowUpResult) -> None:
        # Goal enforcement writes against this root turn, so it runs under its lease.
        if goal_context is None:
            return
        root_call_id = require_trimmed_str(follow_up.root_call_id, "follow-up root_call_id")
        await enforce_goal_turn_contract(goal_context.snapshot.goal.id, root_call_id)

    # mark_processing supplies the UUID token and incremented generation. Receipt
    # identity survives retries; each actual claimed attempt owns a distinct run.
    attempt_root = f"agent_bg_follow_up_attempt_{ownership.token.hex}_{ownership.generation}"
    follow_up = await trigger_agent_follow_up(
        conversation_id=request.conversation_id,
        prompt="",
        seed_part_id=background_follow_up_seed_part_id(completion.job_id),
        trigger_type=completion.trigger_type,
        trigger_display=completion.trigger_display,
        call_id_prefix="agent_bg_follow_up",
        root_call_id=attempt_root,
        extra_metadata={"task_id": completion.job_id, "child_call_id": completion.tool_call_id},
        run_on_duplicate_seed=False,
        run_on_incomplete_duplicate_seed=True,
        prepare_run_kwargs=prepare_run_kwargs,
        run_user_id=request.user_id,
        expected_agent_id=request.agent_id,
        background=True,
        prepare_prompt=prepare_prompt,
        receipt=True,
        after_turn=enforce_goal_turn,
    )
    if follow_up.error is not None:
        error_message = follow_up.error.get("error_message")
        logger.error(
            "Background completion follow-up run failed",
            data={
                "job_id": completion.job_id,
                "conversation_id": request.conversation_id,
                "role": completion.role,
                "tool_name": completion.tool_name,
                "tool_call_id": completion.tool_call_id,
                "error_type": follow_up.error.get("error_type"),
            },
            event="background_job.completion_follow_up.run_failed",
        )
        raise RuntimeError(str(error_message) if error_message else "unknown background follow-up failure")
    return "skipped" if follow_up.skipped else "completed"


async def process_background_follow_up_job(
    *,
    job_id: str,
    request_payload: JsonObject,
    tenant_id: str | None,
) -> None:
    tenant_id = require_trimmed_str(tenant_id, "tenant_id")
    # The persisted caller owns the job's cancellation registration; the payload is validated under its claim,
    # so a malformed delivery is a recorded, bounded failure.
    user_id = require_trimmed_str(request_payload.get("user_id"), "user_id")

    async def work(ownership: BatchJobOwnership) -> str:
        overlay = require_runtime_model_policy_overlay(request_payload, owner="background follow-up job")
        budget_context = require_runtime_budget_context(request_payload, owner="background follow-up job")
        runtime_scope_snapshot = require_runtime_scope_snapshot(request_payload, owner="background follow-up job")
        payload = dict(request_payload)
        payload.pop("model_policy_overlay")
        payload.pop("budget_context")
        payload.pop("runtime_scope_snapshot")
        request = BackgroundFollowUpPayload.model_validate(payload)
        if (
            request.child_job_id != request.completion.job_id
            or request.conversation_id != request.completion.conversation_id
        ):
            raise ValueError("Background follow-up completion identity mismatch")
        set_full_context(
            bearer_token=None,
            agent_id=request.agent_id,
            auth_principal=build_internal_proxy_principal(
                tenant_id=tenant_id,
                user_id=request.user_id,
                runtime_budget_context=budget_context,
                runtime_scope_snapshot=runtime_scope_snapshot,
            ),
        )
        with runtime_model_policy_overlay_scope(overlay):
            return await deliver_background_completion(ownership, request, tenant_id=tenant_id)

    try:
        await run_internal_wake_job(
            job_id=job_id, tenant_id=tenant_id, user_id=user_id, role="Background follow-up", work=work
        )
    finally:
        clear_context()
