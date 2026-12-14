"""Transactional background-completion delivery through the existing batch worker."""

from __future__ import annotations

import hashlib
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.agents.history_rebuilder import format_tool_response_content
from framework.batch.background_follow_up import (
    background_completion_prompt,
    background_follow_up_call_id,
    background_follow_up_seed_part_id,
    is_cancelled_background_result,
    manager_completion_notice,
    owned_background_source,
)
from framework.batch.delegated_parent import ManagerDelivery, deliver_to_delegated_manager
from framework.batch.internal_wake_jobs import run_internal_wake_job
from framework.batch.job_store import JobMetadata, create_job_in_session, is_terminal_async_job_status
from framework.batch.subtree_cancellation import require_background_source_not_stopped
from framework.context.tool_context import build_internal_proxy_principal, clear_context, set_full_context
from framework.database.connection import get_database, tenant_write_scope
from framework.database.conversation_part_read_store import ConversationPartReadStore
from framework.database.conversation_stream_notifications import notify_conversation_stream_changed
from framework.database.job_control.job_claim import (
    BatchJobOwnership,
    job_claim_scope,
    lock_processing_claim_in_session,
)
from framework.database.job_control.job_identity import BACKGROUND_FOLLOW_UP_OPERATION
from framework.database.response_write_fences import fence_current_root_turn
from framework.execution.model_policy_snapshot import (
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from framework.execution.runtime_budget_snapshot import require_runtime_budget_context
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.execution.runtime_scope_snapshot import require_runtime_scope_snapshot
from framework.execution.tool_runtime import ToolRuntimeSnapshot
from framework.execution_contract import (
    CACHED_TOOL_RESULT_KEY,
    build_execution_part_id,
    build_execution_response_part_id,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.child_notice import CHILD_NOTICE_RESULT_KEY, ChildNoticeResult
from framework.services.child_notice_receipts import child_notice_metadata, persist_child_notice_in_session
from framework.services.goal_follow_up_context import GoalFollowUpContext, load_goal_follow_up_context
from framework.services.goal_turn_contract import enforce_goal_turn_contract
from framework.services.root_agent_follow_up_service import AgentFollowUpResult, trigger_agent_follow_up
from framework.settings.run_preferences import load_follow_up_memory_capabilities
from framework.utils.json_types import JsonObject
from framework.utils.validation import require_trimmed_str

logger = get_logger()
ExactString = Annotated[
    str,
    Field(strict=True),
    AfterValidator(lambda value: require_trimmed_str(value, "background follow-up identifier")),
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
    payload: JsonObject,
) -> tuple[str, JsonObject]:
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
    user_id = require_trimmed_str(row["created_by_user_id"], "user_id")
    metadata = row["metadata"]
    config = metadata["config"]
    if config["conversation_id"] != completion.conversation_id:
        raise ValueError("Background completion does not match the child job conversation")
    operation = metadata["operation"]
    model_policy_overlay = require_runtime_model_policy_overlay(
        metadata,
        owner="background completion source job",
    )
    budget_context = require_runtime_budget_context(metadata, owner="background completion source job")
    runtime_scope_snapshot = require_runtime_scope_snapshot(metadata, owner="background completion source job")
    if operation == "tool_async":
        snapshot = ToolRuntimeSnapshot.from_payload(config["tool_runtime"])
    elif operation == "sub_agent_async":
        snapshot = ToolRuntimeSnapshot.from_request_context(RuntimeContext.from_payload(config["request_context"]))
    else:
        raise ValueError("Background completion requires a tool_async or sub_agent_async child")
    context = snapshot.to_request_context()
    context.agent_invocation_mode = AgentInvocationMode.DIRECT
    # The root agent resolves its own policy, and the follow-up turn re-reads the user's memory switch when it runs.
    context.memory_policy = None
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
        items=[{}],
        metadata=JobMetadata(
            operation=BACKGROUND_FOLLOW_UP_OPERATION,
            idempotency_key=identity,
            config=request,
            budget_context=budget_context.model_dump(mode="json", by_alias=True),
            model_policy_overlay=model_policy_overlay,
            runtime_scope_snapshot=runtime_scope_snapshot,
        ),
    )
    if existing is not None:
        request = existing["metadata"]["config"]
    dispatch_payload = dict(request)
    serialized_overlay = model_policy_overlay.to_payload() if model_policy_overlay is not None else None
    if "model_policy_overlay" in dispatch_payload and dispatch_payload["model_policy_overlay"] != serialized_overlay:
        raise ValueError("Background follow-up config model_policy_overlay conflicts with job metadata")
    dispatch_payload["model_policy_overlay"] = serialized_overlay
    dispatch_payload["budget_context"] = budget_context.model_dump(mode="json", by_alias=True)
    dispatch_payload["runtime_scope_snapshot"] = (
        runtime_scope_snapshot.to_payload() if runtime_scope_snapshot is not None else None
    )
    return job_id, dispatch_payload


async def _completion_source_in_session(session: AsyncSession, request: BackgroundFollowUpPayload) -> sa.Row[Any]:
    source = (
        await session.execute(owned_background_source(source_job_id=request.child_job_id, user_id=request.user_id))
    ).one_or_none()
    if source is None:
        raise PermissionError("Background completion source is no longer owned in an editable conversation")
    config = source.metadata["config"]
    if (
        source.metadata["operation"] != ("sub_agent_async" if request.completion.role == "sub-agent" else "tool_async")
        or config["conversation_id"] != request.conversation_id
        or config["tool_call_id"] != request.completion.tool_call_id
        or config["tool_name"] != request.completion.tool_name
        or source.conversation_agent_id != request.agent_id
        or (config["parent_call_id"] == config["root_call_id"] and config["agent_id"] != request.agent_id)
    ):
        raise PermissionError("Background completion does not match its current source")
    if not is_terminal_async_job_status(source.status):
        raise PermissionError("Background completion source has not finished")
    await require_background_source_not_stopped(
        session,
        conversation_id=request.conversation_id,
        root_call_id=config["root_call_id"],
        user_id=request.user_id,
    )
    return source


async def _validate_completion_source(
    ownership: BatchJobOwnership, request: BackgroundFollowUpPayload, *, session: AsyncSession | None = None
) -> dict[str, Any]:
    """Match Stop's source-run then delivery-claim order before fencing the new root."""
    async with tenant_write_scope(session) as write_session:
        source = await _completion_source_in_session(write_session, request)
        await lock_processing_claim_in_session(write_session, ownership)
        await fence_current_root_turn(write_session, request.conversation_id)
        return source.metadata["config"]


async def persist_background_completion_receipt_in_session(
    session: AsyncSession, *, completion: BackgroundCompletion, config: JsonObject, status: str
) -> None:
    """Publish ordinary root input with its result, using the caller's source/claim fence."""
    db = await get_database()
    prompt = background_completion_prompt(
        role=completion.role,
        tool_name=completion.tool_name,
        tool_call_id=completion.tool_call_id,
        job_id=completion.job_id,
        result=completion.result,
        success=completion.success,
        recipient_task_id=config.get("delegation_task_id", completion.job_id),
    )
    result_metadata: dict[str, Any] = {}
    if config["parent_call_id"] == config["root_call_id"]:
        response = await ConversationPartReadStore(db).get_conversation_part(
            build_execution_response_part_id(
                build_execution_part_id(completion.conversation_id, completion.tool_call_id)
            ),
            conversation_id=completion.conversation_id,
            session=session,
        )
        if (
            response is None
            or response.replaced_at is not None
            or response.call_id != completion.tool_call_id
            or response.tool_name != config["tool_name"]
            or response.parent_call_id != config["parent_call_id"]
            or response.root_call_id != config["root_call_id"]
            or response.status != status
            or response.part_type != ("sub_agent_response" if completion.role == "sub-agent" else "tool_response")
        ):
            raise PermissionError("Background completion has no current persisted result")
        result_metadata[CHILD_NOTICE_RESULT_KEY] = ChildNoticeResult(
            content=format_tool_response_content(response),
            tool_call_id=completion.tool_call_id,
            tool_name=completion.tool_name,
            cached_summary=isinstance(response.extra_metadata.get(CACHED_TOOL_RESULT_KEY), dict)
            and bool(response.extra_metadata[CACHED_TOOL_RESULT_KEY]),
        ).model_dump(exclude_none=True)
    # Descendant output remains private to its manager; its root receipt
    # retains the existing completion metadata, not the descendant's result.
    # This is independently authorized conversation input, not output issued
    # by the child. Its source/claim lock stays held in the caller's transaction.
    with job_claim_scope(None):
        await persist_child_notice_in_session(
            session,
            conversation_id=completion.conversation_id,
            part_id=background_follow_up_seed_part_id(completion.job_id),
            root_call_id=background_follow_up_call_id(completion.job_id),
            content=prompt,
            upgrade_pre_receipt_completion=True,
            metadata=child_notice_metadata(
                trigger_type=completion.trigger_type,
                trigger_display=completion.trigger_display,
                source={
                    "task_id": completion.job_id,
                    "child_call_id": completion.tool_call_id,
                    "recipient_task_id": config.get("delegation_task_id", completion.job_id),
                    **result_metadata,
                },
            ),
        )


async def _persist_completion_receipt(
    ownership: BatchJobOwnership, request: BackgroundFollowUpPayload, *, session: AsyncSession | None = None
) -> None:
    """Recover a missing receipt; a producer-published receipt is reused unchanged.

    A caller-provided ``session`` joins the caller's open transaction, which commits the receipt and then notifies
    the conversation stream.
    """
    async with tenant_write_scope(session) as write_session:
        source = await _completion_source_in_session(write_session, request)
        await lock_processing_claim_in_session(write_session, ownership)
        await fence_current_root_turn(write_session, request.conversation_id)
        await persist_background_completion_receipt_in_session(
            write_session, completion=request.completion, config=source.metadata["config"], status=source.status
        )
    if session is None:
        await notify_conversation_stream_changed(request.conversation_id)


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
