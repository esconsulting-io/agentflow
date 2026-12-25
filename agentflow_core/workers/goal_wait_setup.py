"""Durable, explicitly provider-qualified setup of an external goal wait."""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import TypeAdapter
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.artifacts.json_contract import json_values_equal
from agentflow_core.batch.goal_timer_jobs import enqueue_goal_timer, timed_branch_configs
from agentflow_core.batch.internal_wake_jobs import run_internal_wake_job
from agentflow_core.batch.job_store import create_job_in_session, get_status
from agentflow_core.context.tool_context import (
    build_internal_proxy_principal,
    build_service_principal,
    set_full_context,
)
from agentflow_core.database.connection import get_database, tenant_context, tenant_write_scope
from agentflow_core.database.job_control.job_claim import BatchJobOwnership, lock_processing_claim_in_session
from agentflow_core.database.migration_models import BatchJob
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_budget_snapshot import (
    capture_current_runtime_budget_context_payload,
    require_runtime_budget_context,
)
from agentflow_core.execution.runtime_scope_snapshot import (
    capture_current_runtime_scope_snapshot,
    require_runtime_scope_snapshot,
)
from agentflow_core.execution.scoped_runtime import capture_current_runtime_model_policy_overlay
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.errors import GoalServiceError
from agentflow_core.goals.models import (
    GoalCheckpoint,
    GoalContinuationCreate,
    GoalContinuationData,
    GoalSnapshot,
    merge_json_objects,
)
from agentflow_core.goals.service_support import (
    GoalCheckpointMutation as _GoalCheckpointMutation,
    GoalContinuationMutation as _GoalContinuationMutation,
)
from agentflow_core.goals.store import GoalStore
from agentflow_core.goals.wake_types import WakeReason
from agentflow_core.job_admission import JobMetadata
from agentflow_core.plugins.workflow_events import (
    GoalWorkflowPrimitiveType,
    WorkflowEventWaitHandle,
    WorkflowEventWaitRequest,
    durable_workflow_event_provider,
)
from agentflow_core.utils.datetime_utils import as_utc_aware
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import validate_exact_string

GOAL_WAIT_SETUP_OPERATION = "goal_wait_setup"
_TOOL_NAME = "goal_runtime_primitive"


@dataclass(frozen=True, slots=True)
class GoalWorkflowPrimitiveResult:
    """Persisted continuation and resulting goal checkpoint."""

    continuation: GoalContinuationData
    snapshot: GoalSnapshot


def goal_wait_setup_job_id(continuation_id: str) -> str:
    return f"goal_wait_setup_{continuation_id}"


async def request_durable_goal_wait(payload: GoalContinuationCreate, *, primitive, config: JsonObject, user_id: str):
    persisted = await _persist_durable_goal_wait(payload, primitive=primitive, config=config, user_id=user_id)
    if isinstance(persisted, GoalWorkflowPrimitiveResult):
        return persisted
    created, mutation, checkpoint = persisted
    await GoalService._publish_continuation_creation(created)
    await GoalService._publish_goal_checkpoint(mutation, checkpoint)
    return GoalWorkflowPrimitiveResult(continuation=created.continuation, snapshot=mutation.snapshot)


async def _persist_durable_goal_wait(
    payload: GoalContinuationCreate,
    *,
    primitive,
    config: JsonObject,
    user_id: str,
    session: AsyncSession | None = None,
) -> GoalWorkflowPrimitiveResult | tuple[_GoalContinuationMutation, _GoalCheckpointMutation, GoalCheckpoint]:
    """Write the wait and its setup journal in one transaction (the caller's when joined).

    Returns the existing result for a replayed wait, else what the caller publishes after the commit.
    """
    db = await get_database()
    async with write_scope(db, session) as session:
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
            snapshot = await GoalStore.fetch_snapshot(session, continuation.goal_id)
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
    return created, mutation, checkpoint


_WORKFLOW_EVENT_WAIT_REQUEST_ADAPTER = TypeAdapter(WorkflowEventWaitRequest)


async def process_goal_wait_setup_job(
    *, job_id: str, request_payload: JsonObject, tenant_id: str, user_id: str | None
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
            request, config, active = await _mark_setup_dispatching(job_id, claim=claim, user_id=user_id)
            # The capability must cover delayed requests after Stop. Neither this
            # RPC nor the arming RPC holds a database transaction or session.
            if not active:
                await provider.cancel_external_wait_setup(request)
                return {"status": "withdrawn", "continuation_id": request.continuation_id}
            handle = await provider.start_durable_external_wait(request)
            active = await _record_setup_armed(job_id, claim=claim, request=request, config=config, handle=handle)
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


async def _mark_setup_dispatching(
    job_id: str, *, claim: BatchJobOwnership, user_id: str, session: AsyncSession | None = None
) -> tuple[WorkflowEventWaitRequest, dict[str, Any], bool]:
    """Fence the claim and journal the dispatch decision; it commits before the provider is called."""
    async with tenant_write_scope(session) as session:
        await lock_processing_claim_in_session(session, claim)
        job: Any = await session.get(BatchJob, job_id)
        config = job.job_metadata["config"]
        if job.created_by_user_id != user_id:
            raise PermissionError("Goal setup changed actor")
        request = _WORKFLOW_EVENT_WAIT_REQUEST_ADAPTER.validate_python(config["request"])
        if request.user_id != user_id or job_id != goal_wait_setup_job_id(request.continuation_id):
            raise PermissionError("Goal setup lost its exact request identity")
        _continuation, active = await _read_setup_continuation(session, request, config)
        job.job_metadata = {
            **job.job_metadata,
            "config": {**config, "setup_state": "dispatching" if active else "cancelling"},
        }
    return request, config, active


async def _record_setup_armed(
    job_id: str,
    *,
    claim: BatchJobOwnership,
    request: WorkflowEventWaitRequest,
    config: dict[str, Any],
    handle: WorkflowEventWaitHandle,
    session: AsyncSession | None = None,
) -> bool:
    """Link the armed provider wait to a still-active continuation and journal the result."""
    async with tenant_write_scope(session) as session:
        await lock_processing_claim_in_session(session, claim)
        continuation, active = await _read_setup_continuation(session, request, config)
        if active:
            await GoalService.record_continuation_workflow_link(
                continuation.id,
                workflow_id=handle.workflow_id,
                workflow_run_id=handle.workflow_run_id,
                session=session,
            )
        job: Any = await session.get(BatchJob, job_id)
        job.job_metadata = {
            **job.job_metadata,
            "config": {
                **job.job_metadata["config"],
                "setup_state": "armed" if active else "cancelling",
                "workflow_id": handle.workflow_id,
                "workflow_run_id": handle.workflow_run_id,
            },
        }
    return active


async def _record_setup_failure(job_id: str) -> None:
    """Retain ambiguous provider evidence and surface a blocked goal, never pretend cleanup succeeded."""
    recorded = await _record_setup_failure_checkpoint(job_id)
    if recorded is not None:
        await GoalService._publish_goal_checkpoint(*recorded)


async def _record_setup_failure_checkpoint(
    job_id: str, *, session: AsyncSession | None = None
) -> tuple[_GoalCheckpointMutation, GoalCheckpoint] | None:
    """Block the goal in one transaction (the caller's when joined); the caller publishes after the commit."""
    async with tenant_write_scope(session) as session:
        job: Any = await session.get(BatchJob, job_id, with_for_update=True)
        if job is None or job.status != "failed":
            return None
        goal = await GoalStore.fetch_goal_for_update(session, job.job_metadata["config"]["goal_id"])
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
        continuation = GoalStore.continuation_from_row(dict(row))
        if continuation.status != "active" or goal.status != "waiting" or goal.archived_at is not None:
            return None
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
    return mutation, checkpoint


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
    continuation = GoalStore.continuation_from_row(dict(row))
    return continuation, continuation.status == "active" and row["goal_active"] is True


def build_goal_external_wait_request(
    continuation: GoalContinuationData,
    *,
    primitive: GoalWorkflowPrimitiveType,
    config: JsonObject,
    user_id: str,
) -> WorkflowEventWaitRequest:
    return WorkflowEventWaitRequest(
        primitive=_primitive(primitive),
        continuation_id=validate_exact_string(
            continuation.id,
            field_name="continuation.id",
            tool_name=_TOOL_NAME,
            max_length=255,
        ),
        idempotency_key=validate_exact_string(
            continuation.idempotency_key or continuation.id,
            field_name="continuation.idempotency_key",
            tool_name=_TOOL_NAME,
            max_length=255,
        ),
        user_id=validate_exact_string(
            user_id,
            field_name="user_id",
            tool_name=_TOOL_NAME,
            max_length=255,
        ),
        summary=validate_exact_string(
            continuation.summary,
            field_name="continuation.summary",
            tool_name=_TOOL_NAME,
            max_length=4000,
        ),
        config=_json_object(config, "config"),
        metadata=_continuation_metadata(continuation, primitive=primitive),
    )


def _event_transport(
    config: dict[str, Any],
) -> tuple[GoalWorkflowPrimitiveType, dict[str, Any]] | None:
    branches = config.get("branches")
    if isinstance(branches, list):
        event_branches = [branch for branch in branches if branch["waitType"] == "event"]
        if not event_branches:
            return None
        if len(event_branches) == 1:
            return "wait_until", {key: value for key, value in event_branches[0].items() if key not in {"id", "label"}}
        return "wait_for_any", {"branches": event_branches}
    if config.get("waitType") == "event":
        return "wait_until", config
    return None


def _timer_branches(
    continuation: GoalContinuationData,
    *,
    config: dict[str, Any],
) -> list[tuple[str, datetime]]:
    return [
        (branch_id, _timer_fire_at(as_utc_aware(continuation.created_at), branch_config))
        for branch_id, branch_config in timed_branch_configs(config)
    ]


def _timer_fire_at(created_at: datetime, config: dict[str, Any]) -> datetime:
    if "durationMs" in config:
        duration_ms = _positive_int(config.get("durationMs"), "config.durationMs")
        return created_at + timedelta(milliseconds=duration_ms)
    wait_type = config.get("waitType")
    if wait_type == "timer":
        duration_value = _positive_int(config.get("durationValue"), "config.durationValue")
        duration_unit = config.get("durationUnit")
        multipliers = {
            "seconds": 1,
            "minutes": 60,
            "hours": 3600,
            "days": 86400,
        }
        if duration_unit not in multipliers:
            raise GoalServiceError("config.durationUnit must be seconds, minutes, hours, or days")
        return created_at + timedelta(seconds=duration_value * multipliers[duration_unit])
    if wait_type == "date":
        target_date = config.get("targetDate")
        if not isinstance(target_date, str):
            raise GoalServiceError("config.targetDate must be an RFC3339 string")
        parsed = datetime.fromisoformat(f"{target_date[:-1]}+00:00" if target_date.endswith("Z") else target_date)
        if parsed.tzinfo is None:
            raise GoalServiceError("config.targetDate must include a timezone")
        return parsed.astimezone(timezone.utc)
    raise GoalServiceError("Timer branch waitType must be timer or date")


def _positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise GoalServiceError(f"{field_name} must be a positive integer")
    return value


def _continuation_metadata(
    continuation: GoalContinuationData,
    *,
    primitive: GoalWorkflowPrimitiveType,
) -> dict[str, Any]:
    metadata = merge_json_objects(
        continuation.extra_metadata,
        {
            "conversationId": continuation.conversation_id,
            "goalId": continuation.goal_id,
            "goalVersion": continuation.goal_version,
            "primitive": primitive,
        },
    )
    if continuation.expected_event:
        metadata["expectedEvent"] = continuation.expected_event
    return metadata


def _primitive(value: Any) -> GoalWorkflowPrimitiveType:
    if value in {"delay", "wait_until", "wait_for_any"}:
        return value
    raise ToolError(
        "primitive must be one of delay, wait_until, wait_for_any",
        tool_name=_TOOL_NAME,
        is_retryable=False,
        error_type="VALIDATION_ERROR",
    )


def _json_object(value: Any, field_name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ToolError(
            f"{field_name} must be a JSON object",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return dict(value)
