"""Stop a parent's background descendants durably, without touching independent work.

One durable ``subtree_cancellation`` job per Stop runs under the shared internal
job lifecycle (``run_internal_wake_job``). Each attempt fences the subtree in one
transaction, signals every live call (or leaves its Redis tombstone), then waits
a bounded time for the calls to settle. Anything unsettled or unobservable raises
``OperationCancelled`` with the ``incomplete`` outcome, which defers the job; the
next attempt fences, signals and waits again.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import time
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast
import uuid
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator
import sqlalchemy as sa
from sqlalchemy.engine import RowMapping

from agentflow_core.artifacts.json_contract import json_values_equal
from agentflow_core.batch.dispatch import process_async_job
from agentflow_core.batch.job_store import create_job_in_session
from agentflow_core.cancellation import OperationCancelled, deliver_call_cancellation, wait_for_call_inactive
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.job_control.job_identity import (
    SUBTREE_CANCELLATION_OPERATION,
    sub_agent_async_job_id,
)
from agentflow_core.database.migration_models import BatchJob, BatchJobItem
from agentflow_core.database.outbox_contract import WriterIntentTarget
from agentflow_core.database.response_write_fences import (
    RUN_WRITER_KEY,
    WriterIssuer,
    _parsed_run_fence,
    _run_fence,
)
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from agentflow_core.execution_contract import (
    TERMINAL_OUTCOME_INCOMPLETE,
    TERMINAL_OUTCOME_USER_STOPPED,
)
from agentflow_core.job_admission import JobMetadata
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.principal_ref import parse_canonical_principal_id
from agentflow_core.utils.validation import is_exact_str, is_unpadded_str, require_trimmed_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentflow_core.database.job_control.job_claim import BatchJobOwnership
    from agentflow_core.database.response_write_fences import SelectedResponseWriter

SUBTREE_SETTLE_TIMEOUT_SECONDS = 5.0
STOPPED_SENDER_DELIVERY_REASON = "Sender stopped before this update was delivered"
logger = get_logger()


class RootCancellationScope(BaseModel):
    """Exact persisted root authority for stopping work after its foreground run ended."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    root_call_id: str
    agent_id: str
    scope_partition_key: str | None

    @field_validator("root_call_id", "agent_id", "scope_partition_key")
    @classmethod
    def exact_identity(cls, value: str | None) -> str | None:
        if value is not None and not is_exact_str(value):
            raise ValueError("Cancellation scope identities must be nonempty canonical strings")
        return value


class BackgroundCancellationSource(BaseModel):
    """Immutable invocation whose full retained branch this Stop must drain."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    kind: Literal["background_job"]
    task_id: str = Field(min_length=1, max_length=255)


class AdmissionCancellationSource(BaseModel):
    """Actual server producer admission, never a client-supplied time boundary."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    kind: Literal["client_request_admission"]
    admission_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class ConversationRunCancellationSource(BaseModel):
    """A postauthorization Stop of one actual saved terminal root."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    kind: Literal["conversation_run"]
    run_id: str = Field(min_length=1, max_length=255)

    @field_validator("run_id")
    @classmethod
    def exact_run_id(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("run_id must be an exact persisted identity")
        return value


def parse_stop_intent_started_at(value: Any) -> datetime:
    """Decode only the aware ISO value captured from the original server-owned Stop job."""
    if not isinstance(value, str):
        raise ValueError("Retained Stop has no canonical original intent timestamp")
    started_at = datetime.fromisoformat(value)
    if started_at.tzinfo is None or started_at.isoformat() != value:
        raise ValueError("Retained Stop has no canonical original intent timestamp")
    return started_at


async def load_original_stop_timestamps(session: Any, job_ids: list[str]) -> dict[str, datetime]:
    """Resolve first-intent DB clocks together; legacy links never authorize a different Stop source."""
    if not job_ids:
        return {}
    rows = (
        (
            await session.execute(
                sa.text("""
        WITH RECURSIVE attempts AS (
            SELECT job.id AS origin_id, job.id, job.created_at, job.created_by_user_id, job.metadata,
                   ARRAY[job.id]::text[] AS visited
            FROM batch_jobs job
            WHERE job.id=ANY(CAST(:ids AS text[])) AND job.operation='subtree_cancellation'
            UNION ALL
            SELECT attempts.origin_id, prior.id, prior.created_at, prior.created_by_user_id, prior.metadata,
                   attempts.visited || prior.id
            FROM attempts JOIN batch_jobs prior
              ON prior.id=attempts.metadata->>'retry_of_job_id'
             AND prior.created_by_user_id=attempts.created_by_user_id
             AND prior.operation='subtree_cancellation'
             AND prior.metadata->'config'=attempts.metadata->'config'
             AND prior.created_at <= attempts.created_at
             AND NOT prior.id=ANY(attempts.visited)
        )
        SELECT origin_id, created_at FROM attempts WHERE metadata->>'retry_of_job_id' IS NULL
    """),
                {"ids": job_ids},
            )
        )
        .mappings()
        .all()
    )
    clocks = {row["origin_id"]: row["created_at"] for row in rows}
    if set(clocks) != set(job_ids) or any(
        not isinstance(value, datetime) or value.tzinfo is None for value in clocks.values()
    ):
        raise ValueError("Stop has no proven original intent timestamp")
    return clocks


class ResponseCancellationSource(BaseModel):
    """One server-admitted compare response, distinct from its still-running shared turn."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    kind: Literal["response"]
    run_id: str = Field(min_length=1, max_length=255)
    response_root_call_id: str = Field(min_length=1, max_length=255)

    @field_validator("run_id", "response_root_call_id")
    @classmethod
    def exact_identity(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("Response Stop selectors require exact saved identities")
        return value


_CANCELLATION_SOURCE = TypeAdapter(
    Annotated[
        BackgroundCancellationSource
        | AdmissionCancellationSource
        | ConversationRunCancellationSource
        | ResponseCancellationSource,
        Field(discriminator="kind"),
    ]
)


@dataclass(frozen=True)
class RetainedRootStop:
    """One real admitted root in a bounded client-request Stop delivery page."""

    conversation_id: str
    root_scope: RootCancellationScope
    source: AdmissionCancellationSource
    retry_of_job_id: str | None = None


async def enqueue_retained_root_stops_in_session(
    session: Any, *, tenant_id: str, user_id: str, stops: list[RetainedRootStop]
) -> list[tuple[str, dict[str, Any]]]:
    """Reserve one bounded page in one INSERT, using the canonical subtree worker.

    The caller holds the exact admission locks and commits their backlinks in
    this same transaction. Individual producer/drain work remains owned by
    the existing claimed internal-job executor.
    """

    if not 1 <= len(stops) <= 100:
        raise ValueError("Retained Stop delivery requires between one and 100 owned admissions")
    tenant_id = require_trimmed_str(tenant_id, "tenant_id")
    user_id = require_trimmed_str(user_id, "user_id")
    rows = []
    scheduled = []
    for stop in stops:
        config = {
            "background_auth_mode": "internal_proxy",
            "conversation_id": require_trimmed_str(stop.conversation_id, "conversation_id"),
            "parent_call_id": stop.root_scope.root_call_id,
            "root_scope": stop.root_scope.model_dump(),
            "scope_source": stop.source.model_dump(),
        }
        job_id = f"subtree_cancel_{uuid.uuid4().hex}"
        rows.append(
            {
                "id": job_id,
                "created_by_user_id": user_id,
                "status": "queued",
                "total_items": 1,
                "processed_items": 0,
                "metadata": json.loads(
                    JobMetadata(
                        operation=SUBTREE_CANCELLATION_OPERATION,
                        config=config,
                        retry_of_job_id=stop.retry_of_job_id,
                        runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
                    ).to_json()
                ),
                "created_at": datetime.now(timezone.utc),
                "run_after": None,
                "started_at": None,
            }
        )
        scheduled.append((job_id, {"operation": SUBTREE_CANCELLATION_OPERATION, **config}))
    await session.execute(sa.insert(BatchJob.__table__).values(rows))
    await session.execute(
        sa.insert(BatchJobItem.__table__).values(
            [{"job_id": row["id"], "item_index": 0, "item_data": {}, "status": "pending"} for row in rows]
        )
    )
    return scheduled


async def require_background_source_not_stopped(
    session: Any, *, conversation_id: str, root_call_id: str | None, user_id: str
) -> None:
    """A late notification from a Stopped root's subtree must not wake the conversation."""
    if root_call_id is None:
        return
    stopped = await session.scalar(
        sa.text("""
        SELECT extra_metadata->'background_cancelled' = 'true'::jsonb
            OR COALESCE(extra_metadata->'_writer_fence'->'revoked_response_root_call_ids' ? :root_call_id, false)
        FROM conversation_runs
        WHERE conversation_id = :conversation_id AND user_id = :user_id
          AND (root_call_id = :root_call_id
               OR extra_metadata->'_writer_fence'->'response_root_call_ids' ? :root_call_id)
        FOR SHARE
    """),
        {"conversation_id": conversation_id, "root_call_id": root_call_id, "user_id": user_id},
    )
    if stopped:
        raise OperationCancelled(root_call_id, terminal_outcome=TERMINAL_OUTCOME_USER_STOPPED)


async def enqueue_subtree_cancellation_job_in_session(
    session: Any,
    *,
    tenant_id: str,
    user_id: str,
    conversation_id: str,
    parent_call_id: str,
    close_conversation: bool = False,
    root_scope: RootCancellationScope | None = None,
    scope_source: BackgroundCancellationSource
    | AdmissionCancellationSource
    | ConversationRunCancellationSource
    | ResponseCancellationSource
    | None = None,
    retry_of_job_id: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Commit descendant cleanup; an explicit Stop also closes the retained conversation's input."""

    if root_scope is not None and root_scope.root_call_id != parent_call_id:
        raise ValueError("Root cancellation scope must match its exact parent handle")
    config = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": require_trimmed_str(conversation_id, "conversation_id"),
        "parent_call_id": require_trimmed_str(parent_call_id, "parent_call_id"),
        "root_scope": root_scope.model_dump() if root_scope is not None else None,
    }
    if scope_source is not None:
        config["scope_source"] = scope_source.model_dump()
    if close_conversation:
        config["close_conversation"] = True
    job_id = f"subtree_cancel_{uuid.uuid4().hex}"
    await create_job_in_session(
        session,
        job_id=job_id,
        user_id=require_trimmed_str(user_id, "user_id"),
        items=[{}],
        metadata=JobMetadata(
            operation=SUBTREE_CANCELLATION_OPERATION,
            config=config,
            retry_of_job_id=retry_of_job_id,
            runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
        ),
    )
    if root_scope is None and scope_source is None:
        await fence_subtree_deliveries_in_session(
            session,
            conversation_id=conversation_id,
            parent_call_id=parent_call_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )
    return job_id, {"operation": SUBTREE_CANCELLATION_OPERATION, **config}


async def fence_subtree_deliveries_in_session(
    session: Any, *, conversation_id: str, parent_call_id: str, tenant_id: str, user_id: str
) -> None:
    """Cancel the root-wake deliveries a stopped subtree queued, in the transaction that records the Stop.

    The Stop job fences the rest of the subtree later, and a delivery not yet fenced by then can wake its recipient
    in between. Fencing deliveries with the Stop intent closes that window: an unclaimed delivery never starts, and
    a claimed one loses its claim before its prompt is prepared (``lock_processing_claim_in_session``).
    ``statement_timestamp()`` keeps ``completed_at`` at or after the Stop job's ``created_at``, so the job's attempts
    still signal a delivery that is already running and wait for it to settle (``_STOPPED_SINCE``).
    """
    await session.execute(
        sa.text(_DELIVERY_FENCE_SQL),
        {
            "conversation_id": conversation_id,
            "scope_root_call_ids": [parent_call_id],
            "tenant_id": tenant_id,
            "user_id": user_id,
            "reason": STOPPED_SENDER_DELIVERY_REASON,
        },
    )


_STOPPED_SENDER_DELIVERY_SQL = """
    WITH cancelled AS (
        UPDATE batch_jobs delivery SET status = 'cancelled', error = :reason,
            completed_at = statement_timestamp(), processed_items = total_items,
            claim_token = NULL, claim_started_at = NULL, lease_expires_at = NULL,
            heartbeat_at = NULL, abandonment_reason = 'cancelled'
        WHERE delivery.id = :delivery_id AND delivery.operation = 'agent_message_wake'
          AND delivery.status IN ('queued', 'processing')
          AND EXISTS (
              SELECT 1 FROM batch_jobs sender JOIN batch_jobs stop
                ON stop.created_by_user_id = sender.created_by_user_id
               AND stop.operation = 'subtree_cancellation'
               AND stop.created_at >= sender.created_at
               AND stop.metadata->'config'->>'conversation_id' = sender.metadata->'config'->>'conversation_id'
               AND stop.metadata->'config'->>'parent_call_id' = sender.metadata->'config'->>'tool_call_id'
              WHERE sender.id = :source_task_id AND sender.created_by_user_id = :user_id
                AND sender.operation = 'sub_agent_async'
          )
        RETURNING delivery.id
    ), cancelled_items AS (
        UPDATE batch_job_items SET status = 'cancelled', error = :reason, processed_at = statement_timestamp()
        WHERE job_id IN (SELECT id FROM cancelled) AND status IN ('pending', 'processing')
    )
    SELECT EXISTS (SELECT 1 FROM cancelled)
"""


async def cancel_delivery_from_stopped_sender_in_session(
    session: Any, *, delivery_id: str, source_task_id: str, user_id: str
) -> bool:
    """Cancel an agent update whose background sender has a recorded Stop, as the Stop's delivery fence does.

    ``stop_agent`` commits its Stop intent before it signals the sender, so an update the sender commits after
    the Stop's fence, while its run is still unwinding, meets the intent here. Check and cancel are one
    statement in the delivery's own claim transaction: there is no window between them.
    """
    return bool(
        await session.scalar(
            sa.text(_STOPPED_SENDER_DELIVERY_SQL),
            {
                "delivery_id": delivery_id,
                "source_task_id": source_task_id,
                "user_id": user_id,
                "reason": STOPPED_SENDER_DELIVERY_REASON,
            },
        )
    )


def _owned_response_fence(row: Any, *, conversation_id: str, user_id: str, tenant_id: str) -> dict[str, Any]:
    """Validate recorded producer identity without granting a revoked/cancelled writer permission."""

    _, fence = _parsed_run_fence(row)
    issuer = WriterIssuer(
        **{**fence["issuer"], "owner_id": UUID(fence["issuer"]["owner_id"])},
        response_root_call_id=row["root_call_id"],
        target=WriterIntentTarget(kind="scope", conversation_id=conversation_id),
    )
    issuer.require_identity()
    if (
        row["conversation_id"] != conversation_id
        or row["user_id"] != user_id
        or issuer.conversation_id != conversation_id
        or issuer.actor_id != user_id
        or issuer.tenant_name != tenant_id
        or issuer.run_id != row["id"]
        or issuer.generation != row["root_turn_generation"]
        or row["root_call_id"] not in fence["response_root_call_ids"]
    ):
        raise PermissionError("Cancellation does not match its actual recorded producer")
    return fence


def _require_admitted_response_stop_intent(intent: Any) -> None:
    """Require a saved response Stop intent to have exactly the admitted editor-issued shape."""
    if (
        not isinstance(intent, dict)
        or set(intent)
        not in (
            {"job_id", "requested_by", "authority", "tenant_id", "scope_partition_key"},
            {"job_id", "requested_by", "authority", "tenant_id", "scope_partition_key", "started_at"},
        )
        or intent["authority"] != "conversation_editor"
    ):
        raise PermissionError("Response Stop has an invalid admitted intent")
    parse_canonical_principal_id(intent["requested_by"])


async def _response_stop_backlink(
    session: Any,
    intent: dict[str, Any],
    *,
    actor_id: str,
    tenant_id: str,
    scope_partition_key: str | None,
    expected: dict[str, Any],
) -> RowMapping:
    """Load the durable Stop job a saved response intent names and require it to match the selection exactly."""
    previous = (
        (
            await session.execute(
                sa.text("""
                    SELECT id, status, metadata FROM batch_jobs
                    WHERE id=:job_id AND created_by_user_id=:actor_id
                      AND operation=:operation
                """),
                {
                    "job_id": intent["job_id"],
                    "actor_id": actor_id,
                    "tenant_id": tenant_id,
                    "operation": SUBTREE_CANCELLATION_OPERATION,
                },
            )
        )
        .mappings()
        .one_or_none()
    )
    if (
        previous is None
        or previous["status"] not in {"queued", "processing", "completed", "failed", "cancelled"}
        or intent["tenant_id"] != tenant_id
        or intent["scope_partition_key"] != scope_partition_key
        or not json_values_equal(previous["metadata"].get("config"), expected)
    ):
        raise PermissionError("Response Stop lost its exact durable job backlink")
    return previous


async def enqueue_response_stops_in_session(
    session: Any,
    *,
    selected: SelectedResponseWriter,
    conversation_id: str,
    selector_user_id: str,
    tenant_id: str,
    scope_partition_key: str | None,
) -> list[tuple[str, dict[str, Any]]]:
    """Attach actual Stop jobs to already-authorized, atomically revoked compare responses.

    The selection owner holds lease -> run -> conversation and has checked the
    actual editor. This helper records that selector separately from the saved
    producer; neither a response reference nor this internal value grants access.
    """

    parse_canonical_principal_id(selector_user_id)
    row, _ = await _run_fence(session, selected.run_id, exclusive=True)
    fence = _owned_response_fence(row, conversation_id=conversation_id, user_id=selected.actor_id, tenant_id=tenant_id)
    exact_run = await session.scalar(
        sa.text("""
            SELECT run.id FROM conversation_runs run
            JOIN conversations conversation ON conversation.id = run.conversation_id
            WHERE run.id=:run_id AND run.conversation_id=:conversation_id
              AND run.user_id=:actor_id AND run.root_call_id=:root_call_id
              AND run.started_at=:started_at AND run.agent_id=:agent_id
              AND conversation.scope_partition_key IS NOT DISTINCT FROM CAST(:partition AS text)
        """),
        {
            "run_id": selected.run_id,
            "conversation_id": conversation_id,
            "actor_id": selected.actor_id,
            "root_call_id": selected.root_call_id,
            "started_at": selected.started_at,
            "agent_id": selected.agent_id,
            "partition": scope_partition_key,
        },
    )
    if (
        exact_run is None
        or fence["issuer"]["tenant_name"] != tenant_id
        or tuple(fence["response_root_call_ids"]) != selected.response_root_call_ids
        or len(selected.cancellation_handles) != len(selected.response_root_call_ids) - 1
        or not selected.cancellation_handles
        or len(selected.cancellation_handles) != len({root for root, _ in selected.cancellation_handles})
    ):
        raise PermissionError("Response Stop no longer matches its authorized selection")
    stops = dict(fence["response_stops"])
    scheduled = []
    clocks: dict[str, datetime] = {}
    clock_jobs: dict[str, str] = {}
    for root, handle in selected.cancellation_handles:
        if (
            root not in fence["revoked_response_root_call_ids"]
            or fence["response_cancellation_handles"].get(root) != handle
            or handle == selected.root_call_id
        ):
            raise PermissionError("Response Stop cannot drain an unselected or shared producer")
        scope = RootCancellationScope(
            root_call_id=root, agent_id=selected.agent_id, scope_partition_key=scope_partition_key
        )
        source = ResponseCancellationSource(kind="response", run_id=selected.run_id, response_root_call_id=root)
        expected = {
            "background_auth_mode": "internal_proxy",
            "conversation_id": conversation_id,
            "parent_call_id": root,
            "root_scope": scope.model_dump(),
            "scope_source": source.model_dump(),
        }
        previous = None
        if root in stops:
            intent = stops[root]
            _require_admitted_response_stop_intent(intent)
            if "started_at" in intent:
                clocks[root] = parse_stop_intent_started_at(intent["started_at"])
            previous = await _response_stop_backlink(
                session,
                intent,
                actor_id=selected.actor_id,
                tenant_id=tenant_id,
                scope_partition_key=scope_partition_key,
                expected=expected,
            )
            if "started_at" not in intent:
                clock_jobs[root] = previous["id"]
            if previous["status"] not in {"failed", "cancelled"}:
                if previous["status"] == "queued":
                    scheduled.append((previous["id"], {"operation": SUBTREE_CANCELLATION_OPERATION, **expected}))
                continue
        job_id, payload = await enqueue_subtree_cancellation_job_in_session(
            session,
            tenant_id=tenant_id,
            user_id=selected.actor_id,
            conversation_id=conversation_id,
            parent_call_id=root,
            root_scope=scope,
            scope_source=source,
            retry_of_job_id=previous["id"] if previous is not None else None,
        )
        stops[root] = {
            "job_id": job_id,
            "requested_by": selector_user_id,
            "authority": "conversation_editor",
            "tenant_id": tenant_id,
            "scope_partition_key": scope_partition_key,
        }
        if root not in clocks:
            clock_jobs[root] = job_id
        scheduled.append((job_id, payload))
    timestamps = await load_original_stop_timestamps(session, list(clock_jobs.values()))
    for root, job_id in clock_jobs.items():
        clocks[root] = timestamps[job_id]
    for root, started_at in clocks.items():
        stops[root] = {**stops[root], "started_at": started_at.isoformat()}
    await session.execute(
        sa.text("""
            UPDATE conversation_runs SET extra_metadata=jsonb_set(
                extra_metadata, ARRAY[:key,'response_stops'], CAST(:stops AS jsonb)) WHERE id=:run_id
        """),
        {"run_id": selected.run_id, "key": RUN_WRITER_KEY, "stops": json.dumps(stops, allow_nan=False)},
    )
    return scheduled


async def _response_stop_proof(
    session: Any,
    source: ResponseCancellationSource,
    *,
    stop_job_id: str,
    conversation_id: str,
    parent_call_id: str,
    root_scope: RootCancellationScope,
    tenant_id: str,
    user_id: str,
) -> tuple[datetime, str]:
    """Revalidate the admitted loser and recorded handle; never borrow the public turn token."""

    row, _ = await _run_fence(session, source.run_id)
    fence = _owned_response_fence(row, conversation_id=conversation_id, user_id=user_id, tenant_id=tenant_id)
    intent = fence["response_stops"].get(source.response_root_call_id)
    if (
        row["conversation_id"] != conversation_id
        or row["user_id"] != user_id
        or fence["issuer"]["tenant_name"] != tenant_id
        or source.response_root_call_id != parent_call_id
        or root_scope.root_call_id != parent_call_id
        or row["extra_metadata"].get("agent_id") != root_scope.agent_id
        or parent_call_id not in fence["revoked_response_root_call_ids"]
        or not isinstance(intent, dict)
        or set(intent)
        not in (
            {"job_id", "requested_by", "authority", "tenant_id", "scope_partition_key"},
            {"job_id", "requested_by", "authority", "tenant_id", "scope_partition_key", "started_at"},
        )
        or intent["job_id"] != stop_job_id
        or intent["authority"] != "conversation_editor"
        or intent["tenant_id"] != tenant_id
        or intent["scope_partition_key"] != root_scope.scope_partition_key
    ):
        raise PermissionError("Response cancellation has no exact admitted Stop source")
    parse_canonical_principal_id(intent["requested_by"])
    handle = fence["response_cancellation_handles"][parent_call_id]
    if handle == row["root_call_id"]:
        raise PermissionError("Response cancellation cannot stop the shared turn producer")
    started_at = await session.scalar(
        sa.text("""
            SELECT run.started_at FROM conversation_runs run
            JOIN conversations conversation ON conversation.id=run.conversation_id
            WHERE run.id=:run_id AND conversation.scope_partition_key
                IS NOT DISTINCT FROM CAST(:partition AS text)
        """),
        {"run_id": source.run_id, "partition": root_scope.scope_partition_key},
    )
    if not isinstance(started_at, datetime):
        raise PermissionError("Response Stop lost its actual admitted run")
    stop_started_at = (
        parse_stop_intent_started_at(intent["started_at"])
        if "started_at" in intent
        else (await load_original_stop_timestamps(session, [stop_job_id]))[stop_job_id]
    )
    return stop_started_at, handle


def schedule_subtree_cancellation(
    job_id: str, request_payload: dict[str, Any], *, tenant_id: str, user_id: str
) -> None:
    """Low-latency post-commit start; the batch worker recovers the queued job if this is lost."""
    fire_and_forget(
        process_async_job(job_id, request_payload=request_payload, tenant_id=tenant_id, user_id=user_id),
        description="subtree_cancellation.dispatch",
    )


# Execution edges come from request rows and owned background jobs. A background
# job's id (``async_job_id``: role prefix + its request row id) is also its
# cancellation handle; a root-wake delivery registers as ``batch_<job id>``.
# Deliveries are the root-wake jobs a Stopped root's descendants already queued;
# #1731's follow-up job records its caller in its config, not as the job owner.
_SUBTREE_SQL = """
    WITH RECURSIVE edges AS (
        SELECT part.call_id, part.parent_call_id FROM conversation_parts part
        WHERE part.conversation_id = :conversation_id
          AND part.part_type IN ('sub_agent_request', 'tool_request')
          AND NOT EXISTS (
              SELECT 1 FROM batch_jobs foreign_job
              WHERE foreign_job.id IN ('sub_agent_' || part.id, 'tool_' || part.id)
                AND foreign_job.created_by_user_id IS DISTINCT FROM :user_id
          )
        UNION
        SELECT metadata->'config'->>'tool_call_id', metadata->'config'->>'parent_call_id'
        FROM batch_jobs
        WHERE metadata->'config'->>'conversation_id' = :conversation_id
          AND created_by_user_id = :user_id
          AND operation IN ('sub_agent_async', 'tool_async', 'decision')
        UNION
        SELECT successor.metadata->'config'->>'tool_call_id', predecessor.metadata->'config'->>'tool_call_id'
        FROM batch_jobs successor JOIN batch_jobs predecessor
          ON predecessor.id = successor.metadata->'config'->>'continued_from_task_id'
        WHERE successor.created_by_user_id = :user_id AND predecessor.created_by_user_id = :user_id
          AND successor.metadata->'config'->>'conversation_id' = :conversation_id
          AND predecessor.metadata->'config'->>'conversation_id' = :conversation_id
          AND successor.operation = 'sub_agent_async'
          AND predecessor.operation = 'sub_agent_async'
    ), execution_descendants AS (
        SELECT call_id FROM edges WHERE parent_call_id = ANY(CAST(:scope_root_call_ids AS text[]))
        UNION
        SELECT edge.call_id FROM edges edge JOIN execution_descendants parent ON edge.parent_call_id = parent.call_id
    ), descendants AS (
        SELECT id, CASE WHEN operation = 'decision' THEN 'batch_' || id ELSE id END AS call_id,
               status, completed_at FROM batch_jobs
        WHERE metadata->'config'->>'conversation_id' = :conversation_id
          AND metadata->'config'->>'tool_call_id' IN (SELECT call_id FROM execution_descendants)
          AND created_by_user_id = :user_id
          AND operation IN ('sub_agent_async', 'tool_async', 'decision')
    ), deliveries AS (
        SELECT id, 'batch_' || id AS call_id, status, completed_at FROM batch_jobs
        WHERE metadata->'config'->>'conversation_id' = :conversation_id
          AND metadata->'config'->>'child_job_id' IN (SELECT id FROM descendants)
          AND ((operation = 'child_message_wake' AND created_by_user_id = :user_id)
            OR (operation = 'background_completion_follow_up' AND created_by_user_id IS NULL
                AND metadata->'config'->>'user_id' = :user_id))
        UNION
        SELECT id, 'batch_' || id AS call_id, status, completed_at FROM batch_jobs
        WHERE operation = 'agent_message_wake'
          AND created_by_user_id = :user_id
          AND metadata->'config'->>'source_conversation_id' = :conversation_id
          AND metadata->'config'->>'source_call_id' IN (SELECT call_id FROM execution_descendants)
    )
"""

# Rows this Stop already fenced on an earlier attempt are re-signalled and re-awaited;
# rows cancelled before the Stop began are history and are left alone.
_STOPPED_SINCE = """
    UNION SELECT call_id FROM descendants WHERE status = 'cancelled' AND completed_at >= :since
    UNION SELECT call_id FROM deliveries WHERE status = 'cancelled' AND completed_at >= :since
    UNION SELECT call_id FROM conversation_parts
    WHERE conversation_id = :conversation_id AND call_id IN (SELECT call_id FROM execution_descendants)
      AND part_type IN ('sub_agent_request', 'tool_request') AND status = 'cancelled'
      AND completed_at >= CAST(:since AS timestamptz)
"""

_FENCE_SQL = (
    _SUBTREE_SQL  # noqa: S608  # QRY-5[module-constant]: `_SUBTREE_SQL` and `_STOPPED_SINCE` are module-level recursive-CTE fragments
    + """, cancelled AS (
        UPDATE batch_jobs SET status = 'cancelled', error = :reason,
            completed_at = CURRENT_TIMESTAMP, processed_items = total_items,
            claim_token = NULL, claim_started_at = NULL, lease_expires_at = NULL,
            heartbeat_at = NULL, abandonment_reason = 'cancelled'
        WHERE id IN (SELECT id FROM descendants UNION SELECT id FROM deliveries)
          AND status IN ('queued', 'processing')
        RETURNING id
    ), cancelled_items AS (
        UPDATE batch_job_items SET status = 'cancelled', error = :reason, processed_at = CURRENT_TIMESTAMP
        WHERE job_id IN (SELECT id FROM cancelled) AND status IN ('pending', 'processing')
    ), cancelled_parts AS (
        UPDATE conversation_parts SET status = 'cancelled', completed_at = CURRENT_TIMESTAMP
        WHERE conversation_id = :conversation_id AND call_id IN (SELECT call_id FROM execution_descendants)
          AND part_type IN ('sub_agent_request', 'tool_request') AND status IN ('queued', 'running')
        RETURNING id
    ), changed_conversation AS (
        UPDATE conversations SET append_seq = append_seq + 1, structural_version = structural_version + 1
        WHERE id = :conversation_id
          AND (EXISTS (SELECT 1 FROM cancelled) OR EXISTS (SELECT 1 FROM cancelled_parts))
    )
    SELECT call_id FROM descendants WHERE status IN ('queued', 'processing')
    UNION SELECT call_id FROM deliveries WHERE status IN ('queued', 'processing')
    UNION SELECT call_id FROM conversation_parts
    WHERE conversation_id = :conversation_id AND call_id IN (SELECT call_id FROM execution_descendants)
      AND part_type IN ('sub_agent_request', 'tool_request') AND status IN ('queued', 'running')
"""
    + _STOPPED_SINCE
)

_DELIVERY_FENCE_SQL = (
    _SUBTREE_SQL  # noqa: S608  # QRY-5[module-constant]: `_SUBTREE_SQL` is the module-level recursive subtree CTE
    + """, cancelled AS (
        UPDATE batch_jobs SET status = 'cancelled', error = :reason,
            completed_at = statement_timestamp(), processed_items = total_items,
            claim_token = NULL, claim_started_at = NULL, lease_expires_at = NULL,
            heartbeat_at = NULL, abandonment_reason = 'cancelled'
        WHERE id IN (SELECT id FROM deliveries) AND status IN ('queued', 'processing')
        RETURNING id
    ), cancelled_items AS (
        UPDATE batch_job_items SET status = 'cancelled', error = :reason, processed_at = statement_timestamp()
        WHERE job_id IN (SELECT id FROM cancelled) AND status IN ('pending', 'processing')
    )
    SELECT id FROM cancelled
"""
)

_SURVIVORS_SQL = (
    _SUBTREE_SQL  # noqa: S608  # QRY-5[module-constant]: `_SUBTREE_SQL` is the module-level recursive subtree CTE
    + """
    SELECT EXISTS (SELECT 1 FROM descendants WHERE status IN ('queued', 'processing'))
        OR EXISTS (SELECT 1 FROM deliveries WHERE status IN ('queued', 'processing'))
        OR EXISTS (
            SELECT 1 FROM conversation_parts WHERE conversation_id = :conversation_id
              AND call_id IN (SELECT call_id FROM execution_descendants)
              AND part_type IN ('sub_agent_request', 'tool_request') AND status IN ('queued', 'running')
        )
"""
)


async def has_unfinished_background_descendants(
    session: Any, *, conversation_id: str, parent_call_id: str, tenant_id: str, user_id: str
) -> bool:
    """Find unfinished descendant work; the completed recipient's own result is already settled."""
    return bool(
        await session.scalar(
            sa.text(_SURVIVORS_SQL),
            {
                "conversation_id": conversation_id,
                "scope_root_call_ids": [parent_call_id],
                "tenant_id": tenant_id,
                "user_id": user_id,
            },
        )
    )


async def _fence_subtree(
    params: dict[str, Any], root_scope: RootCancellationScope | None, *, session: AsyncSession | None = None
) -> list[str]:
    """Cancel every owned descendant row in one transaction; return the calls to signal."""
    db = await get_database()
    async with write_scope(db, session) as session:
        if root_scope is not None and params["response_stop_root"] is not None:
            await _response_stop_proof(
                session,
                ResponseCancellationSource(
                    kind="response",
                    run_id=params["retained_run_id"],
                    response_root_call_id=params["response_stop_root"],
                ),
                stop_job_id=params["retained_stop_job_id"],
                conversation_id=params["conversation_id"],
                parent_call_id=params["parent_call_id"],
                root_scope=root_scope,
                tenant_id=params["tenant_id"],
                user_id=params["user_id"],
            )
        elif root_scope is not None:
            # Late root notifications check this flag under FOR SHARE, so they
            # serialize behind the fence and observe it once it commits.
            fenced = await session.execute(
                sa.text("""
                SELECT run.id, run.conversation_id, run.root_call_id, run.root_turn_generation,
                       run.user_id, run.status, run.extra_metadata
                FROM conversation_runs run, conversations conversation
                WHERE conversation.id = run.conversation_id
                  AND run.conversation_id = :conversation_id AND run.root_call_id = :root_call_id
                  AND run.user_id = :user_id AND run.agent_id = :agent_id
                  AND (
                      conversation.agent_id = :agent_id
                      OR EXISTS (
                          SELECT 1 FROM client_request_execution_admissions admission
                          JOIN client_request_cancellation_fences fence ON fence.id = admission.fence_id
                          WHERE admission.id = CAST(:retained_admission_id AS uuid)
                            AND admission.stop_job_id = :retained_stop_job_id
                            AND admission.conversation_id = run.conversation_id
                            AND admission.root_call_id = run.root_call_id AND admission.agent_id = :agent_id
                            AND admission.execution_started_at IS NOT NULL
                            AND (admission.drained_at IS NOT NULL OR admission.producer_recovered_at IS NOT NULL)
                            AND fence.user_id = run.user_id
                            AND fence.scope_partition_key IS NOT DISTINCT FROM conversation.scope_partition_key
                            AND fence.stop_requested_at IS NOT NULL
                      )
                      OR (
                          run.id = :retained_run_id
                          AND run.retained_stop_job_id = :retained_stop_job_id
                          AND run.retained_stop_authority IN ('owner', 'tenant_admin')
                          AND run.retained_stop_requested_by <> ''
                          AND (run.retained_stop_authority = 'tenant_admin'
                               OR run.retained_stop_requested_by = run.user_id)
                          AND run.retained_stop_has_scope_partition_key
                          AND run.retained_stop_scope_partition_key
                              IS NOT DISTINCT FROM conversation.scope_partition_key
                      )
                  )
                  AND conversation.scope_partition_key IS NOT DISTINCT FROM CAST(:scope_partition_key AS text)
                  AND run.status IN ('completed', 'failed', 'cancelled')
                FOR SHARE OF run
            """),
                params,
            )
            run = fenced.mappings().one_or_none()
            if run is None:
                raise PermissionError("Background cancellation no longer matches its owned terminal root")
            if "_writer_fence" in run["extra_metadata"]:
                fence = _owned_response_fence(
                    run,
                    conversation_id=params["conversation_id"],
                    user_id=params["user_id"],
                    tenant_id=params["tenant_id"],
                )
                if run["extra_metadata"].get("background_cancelled") is not True or set(
                    fence["revoked_response_root_call_ids"]
                ) != set(fence["response_root_call_ids"]):
                    raise PermissionError("Whole-run Stop has not durably revoked its actual response scopes")
                params["scope_root_call_ids"] = list(fence["response_root_call_ids"])
            else:
                # An actual legacy saved source receives no invented writer set.
                await session.execute(
                    sa.text(
                        "UPDATE conversation_runs SET extra_metadata=jsonb_set("
                        "extra_metadata, '{background_cancelled}', 'true'::jsonb) WHERE id=:id"
                    ),
                    {"id": run["id"]},
                )
        return list((await session.execute(sa.text(_FENCE_SQL), params)).scalars())


def _subtree_params(
    *,
    conversation_id: str,
    parent_call_id: str,
    tenant_id: str,
    user_id: str,
    root_scope: RootCancellationScope | None,
    since: datetime,
    retained_source: AdmissionCancellationSource
    | ConversationRunCancellationSource
    | ResponseCancellationSource
    | None = None,
    stop_job_id: str | None = None,
) -> dict[str, Any]:
    if (retained_source is None) != (stop_job_id is None) or (retained_source is not None and root_scope is None):
        raise ValueError("Retained root Stop requires its exact source, Stop job and root scope")
    return {
        "conversation_id": conversation_id,
        "parent_call_id": parent_call_id,
        "scope_root_call_ids": [parent_call_id],
        "tenant_id": tenant_id,
        "user_id": user_id,
        "reason": "User stopped background work" if root_scope is not None else "Parent sub-agent stopped or failed",
        "since": since,
        "retained_admission_id": retained_source.admission_id
        if isinstance(retained_source, AdmissionCancellationSource)
        else None,
        "retained_run_id": retained_source.run_id
        if isinstance(retained_source, ConversationRunCancellationSource | ResponseCancellationSource)
        else None,
        "response_stop_root": retained_source.response_root_call_id
        if isinstance(retained_source, ResponseCancellationSource)
        else None,
        "retained_stop_job_id": stop_job_id,
        **(root_scope.model_dump() if root_scope is not None else {}),
    }


async def cancel_background_descendants(
    *,
    conversation_id: str,
    parent_call_id: str,
    tenant_id: str,
    user_id: str,
    since: datetime,
    root_scope: RootCancellationScope | None = None,
    retained_source: AdmissionCancellationSource
    | ConversationRunCancellationSource
    | ResponseCancellationSource
    | None = None,
    stop_job_id: str | None = None,
) -> None:
    """One attempt of the Stop that began at ``since``; raises ``OperationCancelled(incomplete)`` until settled."""
    params = _subtree_params(
        conversation_id=conversation_id,
        parent_call_id=parent_call_id,
        tenant_id=tenant_id,
        user_id=user_id,
        root_scope=root_scope,
        since=since,
        retained_source=retained_source,
        stop_job_id=stop_job_id,
    )
    call_ids = await _fence_subtree(params, root_scope)
    for call_id in call_ids:
        if not await deliver_call_cancellation(call_id, tenant=tenant_id, user_id=user_id):
            raise OperationCancelled(call_id, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE)
    if call_ids:
        await notify_conversation_stream_changed(conversation_id, tenant_id=tenant_id)

    deadline = time.monotonic() + SUBTREE_SETTLE_TIMEOUT_SECONDS
    for call_id in call_ids:
        remaining = max(0.0, deadline - time.monotonic())
        if not await wait_for_call_inactive(call_id, timeout=remaining, require_visibility=True):
            raise OperationCancelled(call_id, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE)

    if await _subtree_has_survivors(params):
        raise OperationCancelled(parent_call_id, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE)


async def _subtree_has_survivors(params: dict[str, Any], *, session: AsyncSession | None = None) -> bool:
    """The settled Stop's census: whether any fenced descendant is still unfinished."""
    db = await get_database()
    async with session_scope(db, session) as read_session:
        return bool(await read_session.scalar(sa.text(_SURVIVORS_SQL), params))


async def subtree_cancellation_started_at(job_id: str, *, session: AsyncSession | None = None) -> datetime:
    db = await get_database()
    async with session_scope(db, session) as read_session:
        created_at = await read_session.scalar(
            sa.text("SELECT created_at FROM batch_jobs WHERE id=:id"), {"id": job_id}
        )
    if created_at is None:
        raise ValueError(f"Subtree cancellation job is missing: {job_id}")
    return created_at


# A generic internal wake can complete by skipping work; only this saved outcome proves the Stop itself ran.
_STOP_ITEM_SUCCEEDED = sa.and_(
    BatchJobItem.item_index == 0,
    BatchJobItem.status == "completed",
    BatchJobItem.error.is_(None),
    BatchJobItem.result == {"status": "completed"},
)


def subtree_cancellation_succeeded() -> sa.ColumnElement[bool]:
    """Whether the selected Stop job saw every call it stopped halt, as a column of a ``BatchJob`` query."""
    return sa.and_(
        BatchJob.status == "completed",
        sa.exists().where(BatchJobItem.job_id == BatchJob.id, _STOP_ITEM_SUCCEEDED),
    )


async def read_subtree_cancellation_results(session: Any, job_ids: list[str], *, user_id: str) -> dict[str, Any]:
    """One bounded bulk read of owned Stop producers and their exact saved outcome.

    A generic internal wake can complete by skipping work. Only one successful
    item-zero result reporting completed proves this specific Stop ran.
    Callers still match its config to their actual persisted source scope.
    """
    if not job_ids:
        return {}
    item = BatchJobItem
    outcomes = (
        sa.select(
            item.job_id,
            sa.func.count().label("item_count"),
            sa.func.count().filter(_STOP_ITEM_SUCCEEDED).label("completed_count"),
        )
        .where(item.job_id.in_(job_ids))
        .group_by(item.job_id)
        .subquery()
    )
    rows = (
        await session.execute(
            sa.select(
                BatchJob.id,
                BatchJob.status,
                BatchJob.created_at,
                BatchJob.job_metadata.label("metadata"),
                outcomes.c.item_count,
                outcomes.c.completed_count,
            )
            .outerjoin(outcomes, outcomes.c.job_id == BatchJob.id)
            .where(
                BatchJob.id.in_(job_ids),
                BatchJob.created_by_user_id == user_id,
                BatchJob.operation == SUBTREE_CANCELLATION_OPERATION,
            )
        )
    ).mappings()
    return {row["id"]: row for row in rows}


async def subtree_stopped_since(
    *,
    conversation_id: str,
    parent_call_id: str,
    tenant_id: str,
    user_id: str,
    since: datetime,
    root_scope: RootCancellationScope | None = None,
    session: AsyncSession | None = None,
) -> bool:
    """Whether the Stop that began at ``since`` cancelled any descendant (no event for an empty subtree)."""
    params = _subtree_params(
        conversation_id=conversation_id,
        parent_call_id=parent_call_id,
        tenant_id=tenant_id,
        user_id=user_id,
        root_scope=root_scope,
        since=since,
    )
    db = await get_database()
    async with session_scope(db, session) as read_session:
        if root_scope is not None:
            runs = (
                (
                    await read_session.execute(
                        sa.text("""
                    SELECT run.id, run.conversation_id, run.root_call_id, run.root_turn_generation,
                           run.user_id, run.status, run.extra_metadata
                    FROM conversation_runs run JOIN conversations conversation ON conversation.id=run.conversation_id
                    WHERE run.conversation_id=:conversation_id AND run.root_call_id=:parent_call_id
                      AND run.user_id=:user_id AND run.agent_id=:agent_id
                      AND conversation.scope_partition_key IS NOT DISTINCT FROM CAST(:scope_partition_key AS text)
                    ORDER BY run.id LIMIT 2 FOR SHARE OF run
                """),
                        params,
                    )
                )
                .mappings()
                .all()
            )
            if len(runs) > 1:
                raise PermissionError("Stopped subtree has more than one actual root source")
            if runs and "_writer_fence" in runs[0]["extra_metadata"]:
                fence = _owned_response_fence(
                    runs[0], conversation_id=conversation_id, user_id=user_id, tenant_id=tenant_id
                )
                if runs[0]["extra_metadata"].get("background_cancelled") is not True or set(
                    fence["revoked_response_root_call_ids"]
                ) != set(fence["response_root_call_ids"]):
                    raise PermissionError("Stopped subtree has no admitted whole-run scope revocation")
                params["scope_root_call_ids"] = list(fence["response_root_call_ids"])
        stopped = await read_session.execute(
            # allow[QRY-5/formatted-sql:module-constant]: _SUBTREE_SQL and _STOPPED_SINCE are literal module constants
            sa.text(_SUBTREE_SQL + "SELECT NULL AS call_id WHERE false" + _STOPPED_SINCE + " LIMIT 1"),
            params,
        )
        return stopped.first() is not None


def subtree_cancellation_work(
    *, job_id: str, request_payload: dict[str, Any], tenant_id: str, user_id: str
) -> Callable[[BatchJobOwnership], Awaitable[str]]:
    """Validate a stop job's payload and return the work its internal-wake lifecycle runs."""
    conversation_id = require_trimmed_str(request_payload.get("conversation_id"), "conversation_id")
    parent_call_id = require_trimmed_str(request_payload.get("parent_call_id"), "parent_call_id")
    raw_scope = request_payload.get("root_scope")
    root_scope = RootCancellationScope.model_validate(raw_scope) if raw_scope is not None else None

    async def work(_ownership: BatchJobOwnership) -> str:
        retained_source = None
        if "scope_source" in request_payload:
            source = _CANCELLATION_SOURCE.validate_python(request_payload["scope_source"])
            since = await _retained_scope_started_at(
                source,
                stop_job_id=job_id,
                conversation_id=conversation_id,
                parent_call_id=parent_call_id,
                root_scope=root_scope,
                tenant_id=tenant_id,
                user_id=user_id,
            )
            if isinstance(
                source, AdmissionCancellationSource | ConversationRunCancellationSource | ResponseCancellationSource
            ):
                retained_source = source
        else:
            since = await subtree_cancellation_started_at(job_id)

        await cancel_background_descendants(
            conversation_id=conversation_id,
            parent_call_id=parent_call_id,
            tenant_id=tenant_id,
            user_id=user_id,
            since=since,
            root_scope=root_scope,
            retained_source=retained_source,
            stop_job_id=job_id if retained_source is not None else None,
        )
        return "completed"

    return work


async def _background_stop_started_at(
    session: Any,
    source: BackgroundCancellationSource,
    *,
    stop_job_id: str,
    conversation_id: str,
    parent_call_id: str,
    root_scope: RootCancellationScope | None,
    tenant_id: str,
    user_id: str,
) -> Any:
    """Prove a native sub-agent Stop against its terminal source job and return the recorded Stop start."""

    if root_scope is not None or source.task_id != sub_agent_async_job_id(conversation_id, parent_call_id):
        raise PermissionError("Retained cancellation source does not match its invocation")
    row = (
        await session.execute(
            sa.text("""
                    SELECT created_at, metadata->'config'->'event_wait'->>'cancellation_requested_at' AS stop_started_at
                    FROM batch_jobs
                    WHERE id = :task_id AND created_by_user_id = :user_id
                      AND operation = 'sub_agent_async'
                      AND status IN ('cancelled', 'completed', 'failed')
                      AND metadata->'config'->>'conversation_id' = :conversation_id
                      AND metadata->'config'->>'tool_call_id' = :parent_call_id
                      AND metadata->'config'->'event_wait'->>'cancellation_job_id' = :stop_job_id
                      AND metadata->'config'->'event_wait'->>'state' = 'cancelled'
                      AND metadata->'config'->'event_wait'->>'cancellation_authority' IN ('owner', 'tenant_admin')
                      AND jsonb_typeof(metadata->'config'->'event_wait'->'cancellation_requested_by') = 'string'
                      AND metadata->'config'->'event_wait'->>'cancellation_requested_by' <> ''
                      AND (metadata->'config'->'event_wait'->>'cancellation_authority' = 'tenant_admin'
                           OR metadata->'config'->'event_wait'->>'cancellation_requested_by' = created_by_user_id)
                      AND metadata->'config'->'event_wait' ? 'cancellation_scope_partition_key'
                      AND metadata->'config'->'event_wait'->>'cancellation_scope_partition_key'
                          IS NOT DISTINCT FROM CAST(:scope_partition_key AS text)
                """),
            {
                "task_id": source.task_id,
                "user_id": user_id,
                "tenant_id": tenant_id,
                "conversation_id": conversation_id,
                "parent_call_id": parent_call_id,
                "stop_job_id": stop_job_id,
                "scope_partition_key": current_runtime_scope_partition(),
            },
        )
    ).one_or_none()
    if row is None or not isinstance(row.created_at, datetime):
        raise PermissionError("Native cancellation lost its actual source job")
    return parse_stop_intent_started_at(row.stop_started_at)


async def _admission_stop_started_at(
    session: Any,
    source: AdmissionCancellationSource,
    *,
    stop_job_id: str,
    conversation_id: str,
    parent_call_id: str,
    root_scope: RootCancellationScope,
    user_id: str,
) -> tuple[Any, bool]:
    """Prove an admission Stop against its owned fence; return the Stop start and whether its producer settled."""
    row = (
        await session.execute(
            sa.text("""
                        SELECT admission.created_at, admission.drained_at, admission.producer_recovered_at,
                               fence.stop_requested_at
                        FROM client_request_execution_admissions admission
                        JOIN client_request_cancellation_fences fence ON fence.id = admission.fence_id
                        WHERE admission.id = CAST(:admission_id AS uuid)
                          AND admission.conversation_id = :conversation_id
                          AND admission.root_call_id = :parent_call_id AND admission.agent_id = :agent_id
                          AND admission.stop_job_id = :stop_job_id
                          AND admission.execution_started_at IS NOT NULL
                          AND fence.user_id = :user_id
                          AND fence.scope_partition_key IS NOT DISTINCT FROM CAST(:scope_partition_key AS text)
                          AND fence.stop_requested_at IS NOT NULL
                    """),
            {
                "admission_id": source.admission_id,
                "conversation_id": conversation_id,
                "parent_call_id": parent_call_id,
                "stop_job_id": stop_job_id,
                "agent_id": root_scope.agent_id,
                "user_id": user_id,
                "scope_partition_key": root_scope.scope_partition_key,
            },
        )
    ).one_or_none()
    if row is None:
        raise PermissionError("Retained cancellation admission was not found in its owned scope")
    producer_settled = row.drained_at is not None or row.producer_recovered_at is not None
    return row.stop_requested_at, producer_settled


async def _run_stop_started_at(
    session: Any,
    source: ConversationRunCancellationSource,
    *,
    stop_job_id: str,
    conversation_id: str,
    parent_call_id: str,
    root_scope: RootCancellationScope,
    user_id: str,
) -> Any:
    """Prove a retained run Stop against its terminal run and return the original Stop start."""
    row = (
        await session.execute(
            sa.text("""
                    SELECT run.started_at,
                           (run.retained_stop_started_at IS NOT NULL) AS has_stop_started_at,
                           run.retained_stop_started_at AS stop_started_at
                    FROM conversation_runs run
                    JOIN conversations conversation ON conversation.id = run.conversation_id
                    WHERE run.id = :run_id AND run.conversation_id = :conversation_id
                      AND run.root_call_id = :parent_call_id AND run.user_id = :user_id
                      AND run.agent_id = :agent_id
                      AND run.status IN ('completed', 'failed', 'cancelled')
                      AND conversation.scope_partition_key IS NOT DISTINCT FROM CAST(:scope_partition_key AS text)
                      AND run.retained_stop_job_id = :stop_job_id
                      AND run.retained_stop_authority IN ('owner', 'tenant_admin')
                      AND run.retained_stop_requested_by <> ''
                      AND (run.retained_stop_authority = 'tenant_admin'
                           OR run.retained_stop_requested_by = run.user_id)
                      AND run.retained_stop_has_scope_partition_key
                      AND run.retained_stop_scope_partition_key
                          IS NOT DISTINCT FROM CAST(:scope_partition_key AS text)
                """),
            {
                "run_id": source.run_id,
                "conversation_id": conversation_id,
                "parent_call_id": parent_call_id,
                "agent_id": root_scope.agent_id,
                "user_id": user_id,
                "scope_partition_key": root_scope.scope_partition_key,
                "stop_job_id": stop_job_id,
            },
        )
    ).one_or_none()
    if row is None or not isinstance(row.started_at, datetime):
        raise PermissionError("Retained Stop lost its actual source run")
    return (
        parse_stop_intent_started_at(row.stop_started_at)
        if row.has_stop_started_at
        else (await load_original_stop_timestamps(session, [stop_job_id]))[stop_job_id]
    )


async def _retained_run_writer_revocation(
    session: Any,
    source: AdmissionCancellationSource | ConversationRunCancellationSource,
    *,
    conversation_id: str,
    parent_call_id: str,
    root_scope: RootCancellationScope | None,
    tenant_id: str,
    user_id: str,
) -> tuple[tuple[str, ...], RowMapping | None]:
    """Return the revoked response handles and recovery run when the actual run carries a writer fence."""
    if root_scope is None:
        # The caller already refused admission and run sources without their exact root scope.
        raise PermissionError("Retained run cancellation requires its exact root scope")
    actual_runs = (
        (
            await session.execute(
                sa.text("""
                    SELECT id, conversation_id, root_call_id, root_turn_generation, user_id, status, extra_metadata
                    FROM conversation_runs WHERE conversation_id=:conversation_id AND root_call_id=:root_call_id
                      AND user_id=:user_id AND agent_id=:agent_id
                      AND (CAST(:run_id AS text) IS NULL OR id=:run_id)
                    ORDER BY id LIMIT 2 FOR SHARE
                """),
                {
                    "conversation_id": conversation_id,
                    "root_call_id": parent_call_id,
                    "user_id": user_id,
                    "agent_id": root_scope.agent_id,
                    "run_id": source.run_id if isinstance(source, ConversationRunCancellationSource) else None,
                },
            )
        )
        .mappings()
        .all()
    )
    if len(actual_runs) > 1:
        raise PermissionError("Retained admission does not identify one actual run")
    if not actual_runs or "_writer_fence" not in actual_runs[0]["extra_metadata"]:
        return (), None
    run = actual_runs[0]
    fence = _owned_response_fence(run, conversation_id=conversation_id, user_id=user_id, tenant_id=tenant_id)
    if run["extra_metadata"].get("background_cancelled") is not True or set(
        fence["revoked_response_root_call_ids"]
    ) != set(fence["response_root_call_ids"]):
        raise PermissionError("Retained Stop has no admitted whole-run writer revocation")
    return tuple(fence["response_cancellation_handles"].values()), run


async def _stop_retained_producers(producer_call_ids: Iterable[str], *, tenant_id: str, user_id: str) -> None:
    """Signal each actual producer to stop and require it to be visibly inactive before the census."""
    for actual_handle in producer_call_ids:
        if not config_settings.REDIS_URL or not await deliver_call_cancellation(
            actual_handle, tenant=tenant_id, user_id=user_id
        ):
            raise OperationCancelled(actual_handle, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE)
        if not await wait_for_call_inactive(actual_handle, timeout=0, require_visibility=True):
            raise OperationCancelled(actual_handle, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE)


async def _retained_scope_started_at(
    source: BackgroundCancellationSource
    | AdmissionCancellationSource
    | ConversationRunCancellationSource
    | ResponseCancellationSource,
    *,
    stop_job_id: str,
    conversation_id: str,
    parent_call_id: str,
    root_scope: RootCancellationScope | None,
    tenant_id: str,
    user_id: str,
    session: AsyncSession | None = None,
) -> datetime:
    """Validate the actual source; terminal runs retain their original server-owned Stop cutoff.

    ``session`` serves the source validation; stopping and recovering the producer happen after it.
    """
    producer_settled: bool | None = None
    recovery_run = None
    db = await get_database()
    response_handle = None
    response_handles: tuple[str, ...] = ()
    async with session_scope(db, session) as read_session:
        if isinstance(source, ResponseCancellationSource):
            if root_scope is None:
                raise PermissionError("Response cancellation requires its exact admitted response scope")
            created_at, response_handle = await _response_stop_proof(
                read_session,
                source,
                stop_job_id=stop_job_id,
                conversation_id=conversation_id,
                parent_call_id=parent_call_id,
                root_scope=root_scope,
                tenant_id=tenant_id,
                user_id=user_id,
            )
        elif isinstance(source, BackgroundCancellationSource):
            created_at = await _background_stop_started_at(
                read_session,
                source,
                stop_job_id=stop_job_id,
                conversation_id=conversation_id,
                parent_call_id=parent_call_id,
                root_scope=root_scope,
                tenant_id=tenant_id,
                user_id=user_id,
            )
        elif isinstance(source, AdmissionCancellationSource):
            if root_scope is None or root_scope.root_call_id != parent_call_id:
                raise PermissionError("Retained cancellation source requires its exact root scope")
            created_at, producer_settled = await _admission_stop_started_at(
                read_session,
                source,
                stop_job_id=stop_job_id,
                conversation_id=conversation_id,
                parent_call_id=parent_call_id,
                root_scope=root_scope,
                user_id=user_id,
            )
        else:
            if root_scope is None or root_scope.root_call_id != parent_call_id:
                raise PermissionError("Retained run cancellation requires its exact root scope")
            created_at = await _run_stop_started_at(
                read_session,
                source,
                stop_job_id=stop_job_id,
                conversation_id=conversation_id,
                parent_call_id=parent_call_id,
                root_scope=root_scope,
                user_id=user_id,
            )
        if isinstance(source, AdmissionCancellationSource | ConversationRunCancellationSource):
            response_handles, recovery_run = await _retained_run_writer_revocation(
                read_session,
                source,
                conversation_id=conversation_id,
                parent_call_id=parent_call_id,
                root_scope=root_scope,
                tenant_id=tenant_id,
                user_id=user_id,
            )
    if not isinstance(created_at, datetime) or created_at.tzinfo is None:
        raise PermissionError("Retained cancellation source has no canonical creation time")
    # A durable Stop must itself stop and settle the real producer before its
    # descendant census. Otherwise a lost HTTP signal strands an admission, or
    # a still-running producer can create new descendants after the Stop ends.
    producer_call_id = response_handle or (
        source.task_id if isinstance(source, BackgroundCancellationSource) else parent_call_id
    )
    await _stop_retained_producers(
        dict.fromkeys((producer_call_id, *response_handles)), tenant_id=tenant_id, user_id=user_id
    )
    if producer_settled is False and (
        not isinstance(source, AdmissionCancellationSource)
        or recovery_run is None
        or not await _recover_admission_producer(source.admission_id, stop_job_id, recovery_run)
    ):
        raise OperationCancelled(producer_call_id, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE)
    return created_at


async def _recover_admission_producer(
    admission_id: str, stop_job_id: str, run: RowMapping, *, session: AsyncSession | None = None
) -> bool:
    """Recover lost cleanup only after revoked writers, visible inactivity and lost root authority.

    The caller validated this exact owned run and its complete writer revocation,
    then observed every actual producer handle inactive through healthy Redis.
    An absent Redis key alone cannot prove recovery: its PostgreSQL generation
    must also be released, expired beyond renewal, or superseded. Never invent
    the dead producer's ``drained_at`` callback.
    """
    if run["status"] not in {"completed", "failed", "cancelled"}:
        return False
    issuer = run["extra_metadata"]["_writer_fence"]["issuer"]
    db = await get_database()
    async with write_scope(db, session) as session:
        lease = (
            await session.execute(
                sa.text("""
                    SELECT generation, owner_id, attempt_id, expires_at > clock_timestamp() AS live
                    FROM conversation_root_turn_leases WHERE conversation_id=:conversation_id FOR SHARE
                """),
                {"conversation_id": run["conversation_id"]},
            )
        ).one_or_none()
        if lease is None or lease.generation < issuer["generation"]:
            raise PermissionError("Producer recovery lost its recorded root-turn generation")
        if lease.generation == issuer["generation"] and lease.owner_id is not None:
            if str(lease.owner_id) != issuer["owner_id"] or lease.attempt_id != issuer["attempt_id"]:
                raise PermissionError("Producer recovery does not match its recorded root-turn owner")
            if lease.live:
                return False
        result = await session.execute(
            sa.text("""
                UPDATE client_request_execution_admissions
                SET producer_recovered_at=COALESCE(producer_recovered_at, clock_timestamp())
                WHERE id=CAST(:admission_id AS uuid) AND stop_job_id=:stop_job_id
                  AND conversation_id=:conversation_id AND root_call_id=:root_call_id
                  AND execution_started_at IS NOT NULL AND agent_id=:agent_id
            """),
            {
                "admission_id": admission_id,
                "stop_job_id": stop_job_id,
                "conversation_id": run["conversation_id"],
                "root_call_id": run["root_call_id"],
                "agent_id": run["extra_metadata"]["agent_id"],
            },
        )
        if cast(sa.CursorResult[Any], result).rowcount != 1:
            raise PermissionError("Producer recovery lost its actual Stop admission")
    logger.info(
        "Recovered fenced inactive client-request producer after lost cleanup",
        event="client_request.producer_recovered",
        data={"admission_id": admission_id, "stop_job_id": stop_job_id, "run_id": run["id"]},
    )
    return True


__all__ = [
    "SUBTREE_CANCELLATION_OPERATION",
    "RootCancellationScope",
    "BackgroundCancellationSource",
    "AdmissionCancellationSource",
    "ConversationRunCancellationSource",
    "ResponseCancellationSource",
    "enqueue_response_stops_in_session",
    "RetainedRootStop",
    "cancel_background_descendants",
    "schedule_subtree_cancellation",
    "enqueue_subtree_cancellation_job_in_session",
    "cancel_delivery_from_stopped_sender_in_session",
    "fence_subtree_deliveries_in_session",
    "enqueue_retained_root_stops_in_session",
    "subtree_cancellation_work",
    "require_background_source_not_stopped",
    "subtree_cancellation_started_at",
    "read_subtree_cancellation_results",
    "subtree_cancellation_succeeded",
    "subtree_stopped_since",
]
