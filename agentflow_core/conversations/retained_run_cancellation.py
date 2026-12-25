"""One durable Stop for an authorized terminal run, preserving its original outcome."""

import asyncio
from dataclasses import dataclass
from datetime import datetime
import json
from typing import Any, Literal, cast

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.batch.dispatch import process_async_job
from agentflow_core.batch.subtree_cancellation import (
    ConversationRunCancellationSource,
    RootCancellationScope,
    enqueue_subtree_cancellation_job_in_session,
    load_original_stop_timestamps,
    parse_stop_intent_started_at,
    read_subtree_cancellation_results,
    subtree_stopped_since,
)
from agentflow_core.cancellation import OperationCancelled, wait_for_call_inactive
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.context.tool_context import get_auth_principal, get_tenant_id
from agentflow_core.database.base import ConversationRunData
from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.job_control.job_identity import SUBTREE_CANCELLATION_OPERATION
from agentflow_core.database.migration_models import BatchJob, Conversation, ConversationRun
from agentflow_core.database.response_write_fences import revoke_run_writers_in_session
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.retained_run_cancellation import RetainedRunCancellationReceipt
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.principal_ref import parse_canonical_principal_id

logger = get_logger()


class RetainedStopSourceUnavailable(Exception):
    """The run's saved Stop intent names a Stop job that no longer matches it; the suppression must roll back."""


@dataclass(frozen=True)
class RetainedRunStopResult:
    receipt: RetainedRunCancellationReceipt
    stopped_any: bool


async def _lock_retained_stop_source(
    session: AsyncSession,
    run: ConversationRunData,
    actor: AuthenticatedPrincipal,
    *,
    authority: Literal["owner", "tenant_admin"],
    owner: str,
    scope: RootCancellationScope,
) -> ConversationRun:
    """Lock the exact owned terminal run and its authorized conversation, revoking the run's writers."""
    # Match generated-writer lock ordering before taking the exact source run.
    await session.execute(
        sa.text(
            "SELECT conversation_id FROM conversation_root_turn_leases WHERE conversation_id=:conversation_id FOR SHARE"
        ),
        {"conversation_id": run.conversation_id},
    )
    saved = await session.scalar(
        sa.select(ConversationRun)
        .where(
            ConversationRun.id == run.id,
            ConversationRun.conversation_id == run.conversation_id,
            ConversationRun.user_id == owner,
            ConversationRun.root_call_id == scope.root_call_id,
            ConversationRun.agent_id == scope.agent_id,
            ConversationRun.started_at == run.started_at,
            ConversationRun.status.in_(("completed", "failed", "cancelled")),
        )
        .with_for_update()
    )
    if saved is not None:
        await revoke_run_writers_in_session(session, [(run.conversation_id, run.id)])
    conversation = await session.scalar(
        sa.select(Conversation.id)
        .where(
            Conversation.id == run.conversation_id,
            Conversation.scope_partition_key.is_not_distinct_from(scope.scope_partition_key),
            sa.or_(
                sa.literal(authority == "tenant_admin"),
                Conversation.owner_user_id == actor.user_id,
                ConversationGrantStore.conversation_grant_exists(user_id=actor.user_id, required_access_level="editor"),
            ),
        )
        .with_for_update()
    )
    if saved is None or conversation is None:
        raise PermissionError("Retained Stop no longer matches its owned terminal source")
    return saved


def _retained_stop_intent_is_valid(
    intent: Any, actor: AuthenticatedPrincipal, *, owner: str, scope: RootCancellationScope
) -> bool:
    return not (
        not isinstance(intent, dict)
        or not isinstance(intent.get("job_id"), str)
        or not intent["job_id"]
        or intent.get("tenant_id") != actor.tenant_name
        or "scope_partition_key" not in intent
        or intent["scope_partition_key"] != scope.scope_partition_key
        or intent.get("authority") not in {"owner", "tenant_admin"}
        or not isinstance(intent.get("requested_by"), str)
        or not intent["requested_by"]
        or (intent["authority"] == "owner" and intent["requested_by"] != owner)
    )


async def _load_prior_retained_stop(
    session: AsyncSession,
    intent: Any,
    actor: AuthenticatedPrincipal,
    *,
    owner: str,
    scope: RootCancellationScope,
    expected_config: dict[str, Any],
) -> tuple[BatchJob, datetime] | None:
    """Prove a saved Stop intent's exact owned job and its original start; None when that proof is unavailable."""
    if not _retained_stop_intent_is_valid(intent, actor, owner=owner, scope=scope):
        return None
    previous = await session.scalar(
        sa.select(BatchJob).where(
            BatchJob.id == intent["job_id"],
            BatchJob.created_by_user_id == owner,
            BatchJob.operation == SUBTREE_CANCELLATION_OPERATION,
            BatchJob.job_metadata["config"] == expected_config,
        )
    )
    if previous is None:
        return None
    if "started_at" in intent:
        try:
            return previous, parse_stop_intent_started_at(intent["started_at"])
        except ValueError:
            return None
    # Recover only legacy intents without a saved clock. Every
    # linked attempt must still prove the same owned Stop source.
    try:
        return previous, (await load_original_stop_timestamps(session, [previous.id]))[previous.id]
    except ValueError:
        return None


async def _attempt_retained_stop(
    dispatch: tuple[str, dict] | None,
    actor: AuthenticatedPrincipal,
    *,
    owner: str,
    run_id: str,
    stop_job_id: str,
) -> bool:
    """Run one Stop attempt after commit; True when the attempt itself failed."""
    if dispatch is None:
        return False
    try:
        await asyncio.create_task(
            process_async_job(dispatch[0], request_payload=dispatch[1], tenant_id=actor.tenant_name, user_id=owner)
        )
    except Exception as exc:  # noqa: BLE001 — the saved Stop remains durable, never report an unproven completion
        logger.warning(
            "Retained root Stop attempt did not complete",
            event="retained_run_stop.attempt_unavailable",
            data={"run_id": run_id, "job_id": stop_job_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        return True
    return False


async def _retained_stop_status(
    outcome: dict[str, Any], *, attempt_failed: bool, root_call_id: str
) -> tuple[Literal["STOPPING", "STOPPED", "UNKNOWN"], str | None]:
    status: Literal["STOPPING", "STOPPED", "UNKNOWN"] = "STOPPING"
    reason = None
    if attempt_failed or not config_settings.REDIS_URL:
        status, reason = "UNKNOWN", "DELIVERY_UNAVAILABLE"
    elif outcome["status"] == "completed":
        if outcome["item_count"] != 1 or outcome["completed_count"] != 1:
            status, reason = "UNKNOWN", "STOP_OUTCOME_UNAVAILABLE"
        else:
            try:
                if await wait_for_call_inactive(root_call_id, timeout=0, require_visibility=True):
                    status = "STOPPED"
            except OperationCancelled:
                status, reason = "UNKNOWN", "DELIVERY_UNAVAILABLE"
    elif outcome["status"] not in {"queued", "processing"}:
        status, reason = "UNKNOWN", "STOP_OUTCOME_UNAVAILABLE"
    return status, reason


async def _reserve_retained_stop(
    session: AsyncSession,
    saved: ConversationRun,
    run: ConversationRunData,
    actor: AuthenticatedPrincipal,
    *,
    intent: dict[str, Any],
    previous: BatchJob | None,
    stop_job_id: str | None,
    stop_started_at: datetime | None,
    owner: str,
    scope: RootCancellationScope,
    source: ConversationRunCancellationSource,
    expected_config: dict[str, Any],
) -> tuple[str | None, datetime | None, tuple[str, dict] | None]:
    """Enqueue a new or retried Stop when needed and save its intent; returns (job id, start, dispatch)."""
    dispatch: tuple[str, dict] | None = None
    needs_new_stop = previous is None or cast(str, previous.status) in {"failed", "cancelled"}
    if needs_new_stop:
        stop_job_id, payload = await enqueue_subtree_cancellation_job_in_session(
            session,
            tenant_id=actor.tenant_name,
            user_id=owner,
            conversation_id=run.conversation_id,
            parent_call_id=scope.root_call_id,
            root_scope=scope,
            scope_source=source,
            retry_of_job_id=previous.id if previous is not None else None,
        )
        if stop_started_at is None:
            stop_started_at = await session.scalar(sa.select(BatchJob.created_at).where(BatchJob.id == stop_job_id))
            if not isinstance(stop_started_at, datetime) or stop_started_at.tzinfo is None:
                raise ValueError("New retained Stop has no actual database creation time")
        dispatch = stop_job_id, payload
    elif previous is not None and cast(str, previous.status) == "queued":
        dispatch = cast(str, previous.id), {"operation": SUBTREE_CANCELLATION_OPERATION, **expected_config}
    if needs_new_stop or "started_at" not in intent:
        assert stop_started_at is not None
        # A Stop receipt is operational metadata. The run's accepted
        # outcome and all original clocks stay unchanged, including the
        # ORM's automatic updated_at value on ordinary model updates.
        await session.execute(
            sa.text(
                "UPDATE conversation_runs SET extra_metadata = jsonb_set("
                "extra_metadata, '{retained_stop}', CAST(:metadata AS jsonb)) WHERE id = :run_id"
            ),
            {
                "metadata": json.dumps(
                    {**intent, "job_id": stop_job_id, "started_at": stop_started_at.isoformat()}, allow_nan=False
                ),
                "run_id": saved.id,
            },
        )
    return stop_job_id, stop_started_at, dispatch


async def stop_retained_run(
    run: ConversationRunData,
    actor: AuthenticatedPrincipal,
    *,
    authority: Literal["owner", "tenant_admin"],
) -> RetainedRunStopResult:
    """Called only after the existing run/selected-partition cancellation guard."""
    current = get_auth_principal()
    if (
        authority not in {"owner", "tenant_admin"}
        or current is None
        or current.user_id != actor.user_id
        or get_tenant_id() != actor.tenant_name
        or (authority == "owner" and run.user_id != actor.user_id)
    ):
        raise PermissionError("Retained Stop requires its actual authenticated owner or verified admin")
    try:
        execution_actor = parse_canonical_principal_id(run.user_id) if run.user_id is not None else None
    except ValueError:
        execution_actor = None
    agent_id = run.metadata.get("agent_id")
    base = RetainedRunCancellationReceipt(
        protocol="retained_run_v1",
        run_id=run.id,
        conversation_id=run.conversation_id,
        message_id=run.message_id,
        root_call_id=run.root_call_id,
        agent_id=agent_id if isinstance(agent_id, str) else None,
        tenant_id=actor.tenant_name,
        scope_partition_key=current_runtime_scope_partition(),
        actor=actor.identity,
        execution_actor=execution_actor,
        authority=authority,
        stop_job_id=None,
        status="UNKNOWN",
        confirmed=False,
        reason_code=None,
    )
    if execution_actor is None:
        return RetainedRunStopResult(base.model_copy(update={"reason_code": "CANONICAL_OWNER_UNAVAILABLE"}), False)
    if (
        not run.root_call_id
        or not isinstance(agent_id, str)
        or not agent_id
        or agent_id != agent_id.strip()
        or run.status not in {"completed", "failed", "cancelled"}
    ):
        return RetainedRunStopResult(base.model_copy(update={"reason_code": "ROOT_SOURCE_UNAVAILABLE"}), False)
    scope = RootCancellationScope(
        root_call_id=run.root_call_id, agent_id=agent_id, scope_partition_key=base.scope_partition_key
    )
    source = ConversationRunCancellationSource(kind="conversation_run", run_id=run.id)
    expected_config = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": run.conversation_id,
        "parent_call_id": run.root_call_id,
        "root_scope": scope.model_dump(),
        "scope_source": source.model_dump(),
    }
    owner = execution_actor.user_id
    try:
        stop_job_id, stop_started_at, dispatch = await _record_retained_stop_intent(
            run, actor, authority=authority, owner=owner, scope=scope, source=source, expected_config=expected_config
        )
    except RetainedStopSourceUnavailable:
        return RetainedRunStopResult(base.model_copy(update={"reason_code": "STOP_SOURCE_UNAVAILABLE"}), False)
    attempt_failed = await _attempt_retained_stop(dispatch, actor, owner=owner, run_id=run.id, stop_job_id=stop_job_id)
    async with tenant_session_scope(None) as read_session:
        outcomes = await read_subtree_cancellation_results(read_session, [stop_job_id], user_id=owner)
    outcome = outcomes.get(stop_job_id)
    if (
        outcome is None
        or not isinstance(outcome["metadata"], dict)
        or outcome["metadata"].get("config") != expected_config
    ):
        return RetainedRunStopResult(
            base.model_copy(update={"stop_job_id": stop_job_id, "reason_code": "STOP_OUTCOME_UNAVAILABLE"}), False
        )
    status, reason = await _retained_stop_status(
        outcome, attempt_failed=attempt_failed, root_call_id=scope.root_call_id
    )
    stopped_any = await subtree_stopped_since(
        conversation_id=run.conversation_id,
        parent_call_id=scope.root_call_id,
        tenant_id=actor.tenant_name,
        user_id=owner,
        since=stop_started_at,
        root_scope=scope,
    )
    return RetainedRunStopResult(
        base.model_copy(
            update={
                "stop_job_id": stop_job_id,
                "status": status,
                "confirmed": status == "STOPPED",
                "reason_code": reason,
            }
        ),
        stopped_any,
    )


async def _record_retained_stop_intent(
    run: ConversationRunData,
    actor: AuthenticatedPrincipal,
    *,
    authority: Literal["owner", "tenant_admin"],
    owner: str,
    scope: RootCancellationScope,
    source: ConversationRunCancellationSource,
    expected_config: dict[str, Any],
    session: AsyncSession | None = None,
) -> tuple[str, datetime, tuple[str, dict] | None]:
    """Suppress the run and save (or reuse) its Stop intent in one transaction; returns (job id, start, dispatch).

    Raises :class:`RetainedStopSourceUnavailable` when the saved intent's Stop job no longer matches; the owned
    transaction then rolls the suppression back, and a caller that passed ``session`` must roll back too.
    """
    stop_job_id: str | None = None
    stop_started_at: datetime | None = None
    async with tenant_write_scope(session) as write_session:
        saved = await _lock_retained_stop_source(
            write_session, run, actor, authority=authority, owner=owner, scope=scope
        )
        metadata = cast(dict[str, Any], saved.extra_metadata)
        # Commit suppression with the actual Stop intent, before any producer
        # network drain. Worker census can then retain only a shared run lock.
        await write_session.execute(
            sa.text(
                "UPDATE conversation_runs SET extra_metadata=jsonb_set("
                "extra_metadata, '{background_cancelled}', 'true'::jsonb) WHERE id=:id"
            ),
            {"id": saved.id},
        )
        previous = None
        if "retained_stop" in metadata:
            intent = metadata["retained_stop"]
            prior = await _load_prior_retained_stop(
                write_session, intent, actor, owner=owner, scope=scope, expected_config=expected_config
            )
            if prior is None:
                raise RetainedStopSourceUnavailable
            stop_job_id = intent["job_id"]
            previous, stop_started_at = prior
        else:
            intent = {
                "tenant_id": actor.tenant_name,
                "requested_by": actor.user_id,
                "authority": authority,
                "scope_partition_key": scope.scope_partition_key,
            }
        stop_job_id, stop_started_at, dispatch = await _reserve_retained_stop(
            write_session,
            saved,
            run,
            actor,
            intent=intent,
            previous=previous,
            stop_job_id=stop_job_id,
            stop_started_at=stop_started_at,
            owner=owner,
            scope=scope,
            source=source,
            expected_config=expected_config,
        )
    assert stop_job_id is not None
    assert stop_started_at is not None
    return stop_job_id, stop_started_at, dispatch
