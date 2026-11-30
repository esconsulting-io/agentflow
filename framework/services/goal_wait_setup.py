"""Durable, explicitly provider-qualified setup of an external goal wait."""

from dataclasses import asdict
from typing import Any

from pydantic import TypeAdapter
import sqlalchemy as sa

from framework.artifacts.json_contract import json_values_equal
from framework.batch.internal_wake_jobs import run_internal_wake_job
from framework.batch.job_store import JobMetadata, create_job_in_session, get_status, lock_processing_claim_in_session
from framework.context.tool_context import build_internal_proxy_principal, build_service_principal, set_full_context
from framework.database.connection import get_async_session, get_database, resolved_tenant_name, tenant_context
from framework.database.migration_models import BatchJob
from framework.execution.runtime_budget_snapshot import (
    capture_current_runtime_budget_context_payload,
    require_runtime_budget_context,
)
from framework.execution.runtime_scope_snapshot import (
    capture_current_runtime_scope_snapshot,
    require_runtime_scope_snapshot,
)
from framework.execution.scoped_runtime import capture_current_runtime_model_policy_overlay
from framework.extensions.workflow_events import WorkflowEventWaitRequest, durable_workflow_event_provider
from framework.goals.models import GoalCheckpoint, GoalContinuationCreate
from framework.services.goal_service import GoalService, GoalServiceError
from framework.services.goal_timer_jobs import enqueue_goal_timer
from framework.services.goal_wake import WakeReason

GOAL_WAIT_SETUP_OPERATION = "goal_wait_setup"


def goal_wait_setup_job_id(continuation_id: str) -> str:
    return f"goal_wait_setup_{continuation_id}"


async def request_durable_goal_wait(
    payload: GoalContinuationCreate, *, primitive, config: dict[str, Any], user_id: str
):
    from framework.services.goal_workflow_primitives import (
        GoalWorkflowPrimitiveResult,
        _event_transport,
        _timer_branches,
        build_goal_external_wait_request,
    )

    db = await get_database()
    async with db.async_session_factory() as session:
        created = await GoalService._create_continuation_in_session(session, payload)
        continuation = created.continuation
        transport = _event_transport(config)
        if transport is None:
            raise ValueError("Durable external setup requires an event transport")
        event_primitive, event_config = transport
        request = build_goal_external_wait_request(
            continuation,
            primitive=event_primitive,
            config=event_config,
            user_id=user_id,
        )
        job_id = goal_wait_setup_job_id(continuation.id)
        existing: Any = await session.get(BatchJob, job_id)
        if created.event_sequence is None:
            if existing is None:
                if continuation.workflow_run_id is None:
                    raise GoalServiceError("A historical unlinked wait has no recoverable setup journal")
            elif not json_values_equal(existing.job_metadata["config"]["request"], asdict(request)):
                raise GoalServiceError("Goal wait setup identity was reused with different accepted input")
            elif existing.status in {"failed", "cancelled", "submission_unknown"}:
                raise GoalServiceError("Goal wait setup stopped; inspect its retained receipt before retrying")
            snapshot = await GoalService._fetch_snapshot(session, continuation.goal_id)
            return GoalWorkflowPrimitiveResult(continuation=continuation, snapshot=snapshot)
        for branch_id, run_after in _timer_branches(continuation, config=config):
            await enqueue_goal_timer(
                goal_id=continuation.goal_id,
                conversation_id=continuation.conversation_id,
                continuation_id=continuation.id,
                branch_id=branch_id,
                reason=WakeReason.TIMER_FIRED.value,
                payload={"branch_id": branch_id, "purpose": continuation.summary},
                user_id=user_id,
                run_after=run_after,
                session=session,
            )
        await create_job_in_session(
            session,
            job_id=job_id,
            user_id=user_id,
            items=[],
            metadata=JobMetadata(
                operation=GOAL_WAIT_SETUP_OPERATION,
                tenant_id=resolved_tenant_name(),
                idempotency_key=job_id,
                budget_context=capture_current_runtime_budget_context_payload(),
                model_policy_overlay=capture_current_runtime_model_policy_overlay(),
                runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
                config={
                    "background_auth_mode": "internal_proxy",
                    "goal_id": continuation.goal_id,
                    "conversation_id": continuation.conversation_id,
                    "continuation_id": continuation.id,
                    "request": asdict(request),
                    "setup_state": "prepared",
                },
            ),
        )
        checkpoint = GoalCheckpoint(
            expected_version=created.goal.version,
            outcome="wait",
            actor_type="system",
            actor_id="goal_wait_setup",
            summary=continuation.summary,
            status_message=continuation.summary,
            expected_fire_at=continuation.expected_fire_at,
            source_event_id=continuation.id,
            idempotency_key=f"goal_primitive_wait:{continuation.id}",
            metadata={"continuation_id": continuation.id, "primitive": primitive, "setup_job_id": job_id},
        )
        mutation = await GoalService._record_checkpoint_in_session(session, continuation.goal_id, checkpoint)
        await session.commit()
    await GoalService._publish_continuation_creation(created)
    await GoalService._publish_goal_checkpoint(mutation, checkpoint)
    return GoalWorkflowPrimitiveResult(continuation=continuation, snapshot=mutation.snapshot)


async def process_goal_wait_setup_job(
    *, job_id: str, request_payload: dict[str, Any], tenant_id: str, user_id: str | None
) -> None:
    if user_id is None:
        raise PermissionError("Goal setup has no accepted actor")
    async with tenant_context(tenant_id):
        budget = require_runtime_budget_context(request_payload, owner="goal wait setup")
        scope = require_runtime_scope_snapshot(request_payload, owner="goal wait setup")
        principal = build_service_principal(
            tenant_id=tenant_id, runtime_budget_context=budget, runtime_scope_snapshot=scope
        )
        if principal.user_id != user_id:
            principal = build_internal_proxy_principal(
                tenant_id=tenant_id,
                user_id=user_id,
                runtime_budget_context=budget,
                runtime_scope_snapshot=scope,
            )
        set_full_context(bearer_token=None, auth_principal=principal)

        async def work(claim):
            provider = durable_workflow_event_provider()
            if provider is None:
                raise GoalServiceError("The installed provider cannot safely recover this durable setup")
            async with get_async_session() as session:
                await lock_processing_claim_in_session(session, claim)
                job: Any = await session.get(BatchJob, job_id)
                config = job.job_metadata["config"]
                if job.created_by_user_id != user_id or job.job_metadata["tenant_id"] != tenant_id:
                    raise PermissionError("Goal setup changed actor or tenant")
                request = TypeAdapter(WorkflowEventWaitRequest).validate_python(config["request"])
                if request.user_id != user_id or job_id != goal_wait_setup_job_id(request.continuation_id):
                    raise PermissionError("Goal setup lost its exact request identity")
                continuation, active = await _read_setup_continuation(session, request, config)
                job.job_metadata = {
                    **job.job_metadata,
                    "config": {**config, "setup_state": "dispatching" if active else "cancelling"},
                }
                await session.commit()
            # The capability must cover delayed requests after Stop. Neither this
            # RPC nor the arming RPC holds a database transaction or session.
            if not active:
                await provider.cancel_external_wait_setup(request)
                return {"status": "withdrawn", "continuation_id": request.continuation_id}
            handle = await provider.start_durable_external_wait(request)
            async with get_async_session() as session:
                await lock_processing_claim_in_session(session, claim)
                continuation, active = await _read_setup_continuation(session, request, config)
                if active:
                    await GoalService.record_continuation_workflow_link(
                        continuation.id,
                        workflow_id=handle.workflow_id,
                        workflow_run_id=handle.workflow_run_id,
                        session=session,
                    )
                job = await session.get(BatchJob, job_id)
                job.job_metadata = {
                    **job.job_metadata,
                    "config": {
                        **job.job_metadata["config"],
                        "setup_state": "armed" if active else "cancelling",
                        "workflow_id": handle.workflow_id,
                        "workflow_run_id": handle.workflow_run_id,
                    },
                }
                await session.commit()
            if not active:
                await provider.cancel_external_wait_setup(request)
            return {"status": "armed" if active else "withdrawn", "continuation_id": request.continuation_id}

        await run_internal_wake_job(
            job_id=job_id,
            tenant_id=tenant_id,
            user_id=user_id,
            role="goal wait setup",
            work=work,
            max_attempts=3,
        )
        status = await get_status(job_id)
        if status is not None and status["status"] == "failed":
            await _record_setup_failure(job_id)


async def _record_setup_failure(job_id: str) -> None:
    """Retain ambiguous provider evidence and surface a blocked goal, never pretend cleanup succeeded."""
    async with get_async_session() as session:
        job: Any = await session.get(BatchJob, job_id, with_for_update=True)
        if job is None or job.status != "failed":
            return
        goal = await GoalService._fetch_goal_for_update(session, job.job_metadata["config"]["goal_id"])
        row = (
            (
                await session.execute(
                    sa.text("SELECT * FROM goal_continuations WHERE id=:id"),
                    {"id": job.job_metadata["config"]["continuation_id"]},
                )
            )
            .mappings()
            .one()
        )
        continuation = GoalService._continuation_from_row(dict(row))
        if continuation.status != "active" or goal.status != "waiting" or goal.archived_at is not None:
            return
        checkpoint = GoalCheckpoint(
            expected_version=goal.version,
            outcome="block",
            actor_type="system",
            actor_id="goal_wait_setup",
            summary="External wait setup could not be confirmed. Inspect its retained setup receipt before retrying.",
            status_message="External wait setup needs recovery.",
            idempotency_key=f"goal_wait_setup_failed:{job_id}",
            metadata={"continuation_id": continuation.id, "setup_job_id": job_id, "setup_outcome": "unknown"},
        )
        mutation = await GoalService._record_checkpoint_in_session(session, goal.id, checkpoint)
        await session.commit()
    await GoalService._publish_goal_checkpoint(mutation, checkpoint)


async def _read_setup_continuation(session, request: WorkflowEventWaitRequest, config: dict[str, Any]):
    # Do not take a goal row lock while holding the continuation. Stop owns the
    # goal before closing continuations; callback delivery uses the reverse order.
    # A closed continuation is the arming fence, and its updater will observe a
    # link committed immediately before it acquired this row.
    row = (
        (
            await session.execute(
                sa.text("""
        SELECT c.*, g.archived_at IS NULL AND g.status IN ('in_progress','waiting','blocked') AS goal_active
        FROM goal_continuations c JOIN goal_runs g ON g.id=c.goal_id
        WHERE c.id=:id AND c.goal_id=:goal_id AND c.conversation_id=:conversation_id
        FOR UPDATE OF c
    """),
                {
                    "id": request.continuation_id,
                    "goal_id": config["goal_id"],
                    "conversation_id": config["conversation_id"],
                },
            )
        )
        .mappings()
        .one()
    )
    continuation = GoalService._continuation_from_row(dict(row))
    return continuation, continuation.status == "active" and row["goal_active"] is True
