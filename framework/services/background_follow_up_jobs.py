"""Transactional background-completion delivery through the existing batch worker."""

from __future__ import annotations

import hashlib
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
import sqlalchemy as sa

from framework.batch.background_follow_up import (
    BACKGROUND_FOLLOW_UP_OPERATION,
    background_completion_prompt,
    background_follow_up_call_id,
    background_follow_up_seed_part_id,
    is_cancelled_background_result,
    manager_completion_notice,
    owned_background_source,
)
from framework.batch.internal_wake_jobs import run_internal_wake_job
from framework.batch.job_store import (
    BatchJobOwnership,
    JobMetadata,
    create_job_in_session,
    is_terminal_async_job_status,
    lock_processing_claim_in_session,
)
from framework.batch.subtree_cancellation import require_background_source_not_stopped
from framework.context.tool_context import build_internal_proxy_principal, clear_context, set_full_context
from framework.database.connection import get_async_session, get_current_tenant
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_root_turn_service import fence_current_root_turn
from framework.tools.runtime_context import ToolRuntimeSnapshot
from framework.utils.validation import require_non_empty_str

logger = get_logger()
ExactString = Annotated[
    str,
    Field(strict=True),
    AfterValidator(lambda value: require_non_empty_str(value, "background follow-up identifier")),
]


class BackgroundCompletion(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    job_id: ExactString
    conversation_id: ExactString
    role: Literal["tool", "sub-agent"]
    tool_name: ExactString
    tool_call_id: ExactString
    success: bool
    result: Any
    trigger_type: ExactString
    trigger_display: ExactString
    # The outbox payload mirrors the child job's KB authority; the restored request context carries it.
    knowledge_base_scope: dict[str, Any] | None = Field(default=None, exclude=True)


class BackgroundFollowUpPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    operation: Literal["background_completion_follow_up"] = BACKGROUND_FOLLOW_UP_OPERATION
    background_auth_mode: Literal["internal_proxy"] = "internal_proxy"
    agent_id: ExactString
    conversation_id: ExactString
    child_job_id: ExactString
    user_id: ExactString
    request_context: dict[str, Any]
    completion: BackgroundCompletion
    items: list[Any] = Field(default_factory=list, exclude=True)


def _follow_up_identity(child_job_id: str) -> str:
    return f"{child_job_id}|{background_follow_up_seed_part_id(child_job_id)}"


def background_follow_up_job_id(child_job_id: str) -> str:
    """The one follow-up job a finished background child gets."""
    return f"background_follow_up_{hashlib.sha256(_follow_up_identity(child_job_id).encode()).hexdigest()[:32]}"


async def enqueue_background_follow_up_job(
    *,
    session: Any,
    tenant_id: str,
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    completion = BackgroundCompletion.model_validate(payload)
    # Recovery and inline apply use the same persisted caller, never ambient request credentials.
    row = (
        (
            await session.execute(
                sa.text(
                    "SELECT jobs.created_by_user_id, jobs.metadata, conversations.agent_id "
                    "FROM batch_jobs AS jobs JOIN conversations ON conversations.id=:conversation_id "
                    "WHERE jobs.id=:job_id"
                ),
                {"job_id": completion.job_id, "conversation_id": completion.conversation_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise ValueError("Background completion child or conversation no longer exists")
    user_id = require_non_empty_str(row["created_by_user_id"], "user_id")
    metadata = row["metadata"]
    config = metadata["config"]
    if metadata["tenant_id"] != tenant_id or config["conversation_id"] != completion.conversation_id:
        raise ValueError("Background completion does not match the child job tenant/conversation")
    operation = metadata["operation"]
    if operation == "tool_async":
        snapshot = ToolRuntimeSnapshot.from_payload(config["tool_runtime"])
    elif operation == "sub_agent_async":
        snapshot = ToolRuntimeSnapshot.from_request_context(RuntimeContext.from_payload(config["request_context"]))
    else:
        raise ValueError("Background completion requires a tool_async or sub_agent_async child")
    context = snapshot.to_request_context()
    context.agent_invocation_mode = AgentInvocationMode.DIRECT
    if context.goal_mode_active:
        context.tool_approval_policies = None
    context.goal_mode_active = False
    context.goal_unattended = False
    context.goal_autonomy = None
    request = BackgroundFollowUpPayload(
        agent_id=row["agent_id"],
        conversation_id=completion.conversation_id,
        child_job_id=completion.job_id,
        user_id=user_id,
        request_context=context.to_payload(),
        completion=completion,
    ).model_dump()
    identity = _follow_up_identity(completion.job_id)
    job_id = background_follow_up_job_id(completion.job_id)
    existing = await create_job_in_session(
        session,
        job_id=job_id,
        user_id=None,
        items=[],
        metadata=JobMetadata(
            operation=BACKGROUND_FOLLOW_UP_OPERATION, tenant_id=tenant_id, idempotency_key=identity, config=request
        ),
    )
    if existing is not None:
        return job_id, existing["metadata"]["config"]
    return job_id, request


async def _validate_completion_source(ownership: BatchJobOwnership, request: BackgroundFollowUpPayload) -> None:
    """Validate once, under root authority: lease fence first, then the job claim, then the source."""
    async with get_async_session() as session, session.begin():
        await fence_current_root_turn(session, request.conversation_id)
        await lock_processing_claim_in_session(session, ownership)
        source = (
            await session.execute(owned_background_source(source_job_id=request.child_job_id, user_id=request.user_id))
        ).one_or_none()
        if source is None:
            raise PermissionError("Background completion source is no longer owned in an editable conversation")
        if not is_terminal_async_job_status(source.status):
            raise PermissionError("Background completion source has not finished")
        # A late notification from a Stopped root's subtree must not wake the conversation.
        await require_background_source_not_stopped(
            session,
            conversation_id=request.conversation_id,
            root_call_id=source.metadata["config"].get("root_call_id"),
            user_id=request.user_id,
        )


async def deliver_background_completion(ownership: BatchJobOwnership, request: BackgroundFollowUpPayload) -> str:
    """Continue the root conversation with one background result; returns the saved job status."""
    from framework.batch.delegated_parent import ManagerDelivery, deliver_to_delegated_manager
    from framework.services.goal_follow_up_context import GoalFollowUpContext, load_goal_follow_up_context
    from framework.services.root_agent_follow_up_service import AgentFollowUpResult, trigger_agent_follow_up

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
        tenant_id=require_non_empty_str(get_current_tenant(), "tenant_id"),
        user_id=request.user_id,
    )
    if delivery is ManagerDelivery.DELIVERED:
        return "completed"
    if delivery is ManagerDelivery.MANAGER_FINISHED and is_cancelled_background_result(completion.result):
        # The manager's own Stop or terminal state already settled this child.
        return "skipped"
    request_context = RuntimeContext.from_payload(request.request_context)
    goal_context: GoalFollowUpContext | None = None

    async def prepare_prompt() -> str:
        await _validate_completion_source(ownership, request)
        return background_completion_prompt(
            role=completion.role,
            tool_name=completion.tool_name,
            tool_call_id=completion.tool_call_id,
            job_id=completion.job_id,
            result=completion.result,
            success=completion.success,
        )

    async def prepare_run_kwargs() -> dict[str, Any]:
        nonlocal goal_context
        goal_context = await load_goal_follow_up_context(
            conversation_id=request.conversation_id, request_context=request_context
        )
        return {
            "enable_reflection": False,
            "request_context": goal_context.request_context if goal_context is not None else request_context,
        }

    async def review_goal_turn(follow_up: AgentFollowUpResult) -> None:
        # Goal review and enforcement write against this root turn, so they run under its lease.
        from framework.services.goal_turn_contract import enforce_goal_turn_contract
        from framework.services.goal_turn_review import review_goal_turn_best_effort

        if goal_context is None:
            return
        root_call_id = require_non_empty_str(follow_up.root_call_id, "follow-up root_call_id")
        await review_goal_turn_best_effort(
            conversation_id=request.conversation_id,
            root_call_id=root_call_id,
            goal_id=goal_context.snapshot.goal.id,
            expected_goal_version=goal_context.snapshot.goal.version,
        )
        await enforce_goal_turn_contract(goal_context.snapshot.goal.id, root_call_id)

    follow_up = await trigger_agent_follow_up(
        conversation_id=request.conversation_id,
        prompt="",
        seed_part_id=background_follow_up_seed_part_id(completion.job_id),
        trigger_type=completion.trigger_type,
        trigger_display=completion.trigger_display,
        call_id_prefix="agent_bg_follow_up",
        root_call_id=background_follow_up_call_id(completion.job_id),
        extra_metadata={"task_id": completion.job_id, "child_call_id": completion.tool_call_id},
        run_on_duplicate_seed=False,
        run_on_incomplete_duplicate_seed=True,
        prepare_run_kwargs=prepare_run_kwargs,
        run_user_id=request.user_id,
        expected_agent_id=request.agent_id,
        background=True,
        prepare_prompt=prepare_prompt,
        receipt=True,
        after_turn=review_goal_turn,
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
        )
        raise RuntimeError(str(error_message) if error_message else "unknown background follow-up failure")
    return "skipped" if follow_up.skipped else "completed"


async def process_background_follow_up_job(
    *,
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str | None,
) -> None:
    tenant_id = require_non_empty_str(tenant_id, "tenant_id")
    # The persisted caller owns the job's cancellation registration; the payload is validated under its claim,
    # so a malformed delivery is a recorded, bounded failure.
    user_id = require_non_empty_str(request_payload.get("user_id"), "user_id")

    async def work(ownership: BatchJobOwnership) -> str:
        request = BackgroundFollowUpPayload.model_validate(request_payload)
        if (
            request.child_job_id != request.completion.job_id
            or request.conversation_id != request.completion.conversation_id
        ):
            raise ValueError("Background follow-up completion identity mismatch")
        set_full_context(
            bearer_token=None,
            tenant_id=tenant_id,
            user_id=request.user_id,
            agent_id=request.agent_id,
            auth_principal=build_internal_proxy_principal(tenant_id=tenant_id, user_id=request.user_id),
        )
        return await deliver_background_completion(ownership, request)

    try:
        await run_internal_wake_job(
            job_id=job_id, tenant_id=tenant_id, user_id=user_id, role="Background follow-up", work=work
        )
    finally:
        clear_context()
