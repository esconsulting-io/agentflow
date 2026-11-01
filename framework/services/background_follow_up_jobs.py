"""Transactional background-completion delivery through the existing batch worker."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
import sqlalchemy as sa

from framework.batch.background_follow_up import background_follow_up_seed_part_id
from framework.batch.job_store import (
    BatchJobClaimLost,
    JobMetadata,
    RetryProcessingOutcome,
    create_job_in_session,
    mark_completed,
    mark_failed,
    mark_processing,
    retry_processing_job,
    run_with_processing_lease,
)
from framework.context.tool_context import build_internal_proxy_principal, clear_context, set_full_context
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.logging.enhanced_logger import get_logger
from framework.tools.runtime_context import ToolRuntimeSnapshot
from framework.utils.validation import require_non_empty_str

BACKGROUND_FOLLOW_UP_OPERATION = "background_completion_follow_up"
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
    identity = f"{completion.job_id}|{background_follow_up_seed_part_id(completion.job_id)}"
    job_id = f"background_follow_up_{hashlib.sha256(identity.encode()).hexdigest()[:32]}"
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


async def process_background_follow_up_job(
    *,
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str | None,
) -> None:
    ownership = await mark_processing(job_id)
    if ownership is None:
        return
    try:
        request = BackgroundFollowUpPayload.model_validate(request_payload)
        tenant_id = require_non_empty_str(tenant_id, "tenant_id")
        if (
            request.child_job_id != request.completion.job_id
            or request.conversation_id != request.completion.conversation_id
        ):
            raise ValueError("Background follow-up completion identity mismatch")
        context = RuntimeContext.from_payload(request.request_context)
        set_full_context(
            bearer_token=None,
            tenant_id=tenant_id,
            user_id=request.user_id,
            agent_id=request.agent_id,
            auth_principal=build_internal_proxy_principal(tenant_id=tenant_id, user_id=request.user_id),
        )
        from framework.batch.processor import (
            ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS,
            BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
            _trigger_agent_background_follow_up,
        )

        # Bound admission and execution together so contention cannot renew the claim indefinitely.
        async with asyncio.timeout(BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS):
            await run_with_processing_lease(
                _trigger_agent_background_follow_up(
                    **request.completion.model_dump(), request_context=context, expected_agent_id=request.agent_id
                ),
                ownership,
                interval_seconds=ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS,
            )
        await mark_completed(ownership)
    except BatchJobClaimLost:
        return
    except Exception as exc:  # noqa: BLE001 - failed delivery must be bounded and operator-visible.
        error = "Background follow-up timed out" if isinstance(exc, TimeoutError) else str(exc)
        outcome = await retry_processing_job(ownership, error, max_attempts=3, retry_backoff_seconds=30)
        if outcome is RetryProcessingOutcome.EXHAUSTED:
            await mark_failed(ownership, error)
        logger.warning(
            "Background completion follow-up delivery failed",
            event="background_follow_up_delivery_failed",
            data={"job_id": job_id, "outcome": outcome.value, "error_type": type(exc).__name__},
            exc_info=True,
        )
    finally:
        clear_context()
