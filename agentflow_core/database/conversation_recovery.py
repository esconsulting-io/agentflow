"""Connection-owned recovery rows backed by a complete transactional change index."""

from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast

from sqlalchemy import String, any_, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database import conversation_part_queries, conversation_run_store
from agentflow_core.database.base import (
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
    ConversationPartData,
    ConversationRunData,
    ExecutionMetricData,
)
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.conversation_stream_signatures import pending_execution_signature
from agentflow_core.database.execution_metric_store import conversation_metrics_query, execution_metric_to_data
from agentflow_core.database.migration_models import ConversationRun, ExecutionMetric
from agentflow_core.execution_contract import EXECUTION_REQUEST_PART_TYPES, PENDING_EXECUTION_STATUSES
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool

# Committed root-wake intents not yet run: they keep a conversation stream live
# between a child's completion or message and its parent's turn.
PENDING_ROOT_WAKE_SQL = """
    EXISTS (
        SELECT 1 FROM persistence_outbox
        WHERE handler IN ('trigger_background_follow_up', 'trigger_child_message_wake')
          AND payload->>'conversation_id' = :conversation_id
          AND next_retry_at < 'infinity'::timestamptz
    ) OR EXISTS (
        SELECT 1 FROM batch_jobs
        WHERE operation IN ('background_completion_follow_up', 'child_message_wake')
          AND status IN ('queued', 'processing')
          AND metadata->'config'->>'conversation_id' = :conversation_id
    ) OR EXISTS (
        SELECT 1 FROM batch_jobs
        WHERE operation = 'agent_message_wake'
          AND status IN ('queued', 'processing')
          AND metadata->'config'->>'conversation_id' = :conversation_id
    )
"""

# A later commit can have a lower XID than a commit already observed. Include both
# the indexed new-XID range and each transaction active at the preceding snapshot.
# pg_current_xact_id() in the trigger records the top-level, full-width XID even
# inside savepoints; pg_visible_in_snapshot does not support subtransaction XIDs.
# The ordered, parameterized unit range keeps the active-XID branch on the covering
# index even when a populated migration seeds almost every identity with one XID.
RECOVERY_CHANGE_IDS_SQL = """
    SELECT entity_kind, entity_id FROM conversation_recovery_changes
    WHERE conversation_id = :conversation_id
      AND writer_xid >= pg_snapshot_xmax(CAST(CAST(:snapshot AS text) AS pg_snapshot))::text::numeric
    UNION ALL
    SELECT c.entity_kind, c.entity_id
    FROM pg_snapshot_xip(CAST(CAST(:snapshot AS text) AS pg_snapshot)) x(xid)
    CROSS JOIN LATERAL (
        SELECT entity_kind, entity_id FROM conversation_recovery_changes
        WHERE conversation_id = :conversation_id
          AND writer_xid >= x.xid::text::numeric AND writer_xid < x.xid::text::numeric + 1
        ORDER BY writer_xid, entity_kind, entity_id
        OFFSET 0
    ) c
"""


@dataclass(frozen=True)
class ConversationRecoverySource:
    database_owner: object
    database_name: str
    conversation_id: str
    snapshot: str
    parts: dict[str, ConversationPartData]
    metrics: dict[str, ExecutionMetricData]
    runs: dict[str, ConversationRunData]
    hydrated_parts: list[ConversationPartData]
    changed_part_ids: frozenset[str] = frozenset()
    changed_metric_ids: frozenset[str] = frozenset()
    changed_artifact_ids: frozenset[str] = frozenset()
    trace_references: dict[str, bytes] = field(default_factory=dict)


async def get_conversation_recovery_source(
    db: "PostgreSQLSessionPool", conversation_id: str, previous: ConversationRecoverySource | None = None
) -> ConversationRecoverySource:
    """Read changed bodies and deletion identities in one repeatable-read snapshot.

    This is not a process/global response cache: the stream owns this state and
    reprojects it using current grants, privacy, citations, runs and warnings.
    """
    # Owns its session: the snapshot isolation level must be set before the first statement.
    async with session_scope(db, None) as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        database_name, snapshot = (
            await session.execute(text("SELECT current_database(), pg_current_snapshot()::text"))
        ).one()
        if previous is not None and (
            previous.database_owner is not db
            or previous.database_name != database_name
            or previous.conversation_id != conversation_id
        ):
            raise ValueError("Recovery source belongs to a different conversation or tenant database")
        if previous is None:
            part_ids = metric_ids = run_ids = None
            artifact_ids = []
        else:
            changes = (
                await session.execute(
                    text(RECOVERY_CHANGE_IDS_SQL),
                    {
                        "conversation_id": conversation_id,
                        "snapshot": previous.snapshot,
                    },
                )
            ).all()
            part_ids = [row.entity_id for row in changes if row.entity_kind == "part"]
            metric_ids = [row.entity_id for row in changes if row.entity_kind == "metric"]
            run_ids = [row.entity_id for row in changes if row.entity_kind == "run"]
            artifact_ids = [row.entity_id for row in changes if row.entity_kind == "artifact"]
        parts = (
            await ConversationPartReadStore(db).get_conversation_parts(
                conversation_id,
                part_ids=part_ids,
                omit_summarized_tool_output=True,
                hydrate_trace_payloads=False,
                session=session,
            )
            if part_ids is None or part_ids
            else []
        )
        query = conversation_metrics_query(conversation_id)
        if metric_ids is not None:
            query = query.where(
                ExecutionMetric.id == any_(bindparam("recovery_metric_ids", metric_ids, type_=ARRAY(String)))
            )
        metrics = (
            [execution_metric_to_data(row) for row in (await session.execute(query)).scalars()]
            if metric_ids is None or metric_ids
            else []
        )
        run_query = conversation_run_store.conversation_runs_query(conversation_id, limit=None)
        if run_ids is not None:
            run_query = run_query.where(
                ConversationRun.id == any_(bindparam("recovery_run_ids", run_ids, type_=ARRAY(String)))
            )
        runs = (
            [
                conversation_run_store.conversation_run_to_data(row)
                for row in (await session.execute(run_query)).scalars()
            ]
            if run_ids is None or run_ids
            else []
        )
        # Never mutate the preceding snapshot: it is still used to compute the public delta.
        changed_parts = set(part_ids or ())
        changed_metrics = set(metric_ids or ())
        next_parts = (
            {}
            if previous is None
            else {key: value for key, value in previous.parts.items() if key not in changed_parts}
        )
        next_metrics = (
            {}
            if previous is None
            else {key: value for key, value in previous.metrics.items() if key not in changed_metrics}
        )
        changed_runs = set(run_ids or ())
        next_runs = (
            {} if previous is None else {key: value for key, value in previous.runs.items() if key not in changed_runs}
        )
        next_runs.update((row.id, row) for row in runs)
        next_parts.update((row.id, row) for row in parts)
        next_metrics.update((row.id, row) for row in metrics)
        # 0417 records every sidecar-link write as a part change in this same
        # transactional index. Initial reads are complete; later reads need only
        # changed identities, including tombstones and out-of-order commits.
        trace_query = text(
            "SELECT t.part_id, t.content_hash FROM agent_lab_trace_phase_payloads t "  # noqa: S608  # QRY-5[literal-fragment]: literal optional clause; ids are a bound array
            "JOIN conversation_parts p ON p.id=t.part_id WHERE p.conversation_id=:conversation_id"
            + (" AND t.part_id=ANY(:recovery_trace_ids)" if part_ids is not None else "")
        )
        if part_ids is not None:
            trace_query = trace_query.bindparams(bindparam("recovery_trace_ids", part_ids, type_=ARRAY(String)))
        changed_references = {
            str(row.part_id): bytes(row.content_hash)
            for row in (
                await session.execute(trace_query, {"conversation_id": conversation_id})
                if part_ids is None or part_ids
                else ()
            )
        }
        trace_references = (
            {}
            if previous is None
            else {key: value for key, value in previous.trace_references.items() if key not in changed_parts}
        )
        trace_references.update(changed_references)
        changed_traces = (
            set(trace_references)
            if previous is None
            else {key for key in changed_parts if trace_references.get(key) != previous.trace_references.get(key)}
        )
        changed_parts.update(changed_traces)
        previous_hydrated = {part.id: part for part in previous.hydrated_parts} if previous is not None else {}
        hydrate = [part for key, part in next_parts.items() if previous is None or key in changed_parts]
        refreshed = {
            part.id: part for part in await conversation_part_queries.hydrate_trace_phase_payloads(session, hydrate)
        }
        hydrated_parts = [
            refreshed[part.id] if part.id in refreshed else previous_hydrated[part.id]
            for part in sorted(next_parts.values(), key=lambda part: (part.seq, part.started_at, part.id))
        ]

    return ConversationRecoverySource(
        database_owner=db,
        database_name=database_name,
        conversation_id=conversation_id,
        snapshot=snapshot,
        parts=next_parts,
        metrics=next_metrics,
        runs=next_runs,
        hydrated_parts=hydrated_parts,
        changed_part_ids=frozenset(changed_parts),
        changed_metric_ids=frozenset(changed_metrics),
        changed_artifact_ids=frozenset(artifact_ids),
        trace_references=trace_references,
    )


class ConversationPartStats(TypedDict):
    type_counts: dict[str, int]
    total: int
    latest_time: datetime | None
    max_seq: int | None
    streaming_text_count: int
    streaming_text_signature: str | None
    pending_execution_count: int
    pending_execution_signature: str | None
    pending_collaboration: bool


class ConversationChangeToken(TypedDict):
    replay_version: int
    updated_at: datetime
    runs_updated_at: datetime | None
    markers_updated_at: datetime | None
    pending_collaboration: bool
    recovery_changed: NotRequired[bool]


@dataclass(frozen=True, slots=True)
class ConversationStreamStore:
    db: "PostgreSQLSessionPool"

    async def get_conversation_parts_stats(
        self, conversation_id: str, *, session: AsyncSession | None = None
    ) -> ConversationPartStats:
        """Get aggregate stats for a conversation's active parts in one round-trip.

        Stats describe the active conversation view: replaced parts (rows
        whose turn was superseded by a regenerate) are excluded from
        counts, max_seq, latest_time, streaming-text counts, and pending-
        execution counts. The conversation stream probe uses these stats
        to drive cursor and active-state detection, so they must reflect
        only what the user can see.
        """
        try:
            async with session_scope(self.db, session) as scoped:
                row = (
                    (
                        await scoped.execute(
                            text(
                                """
                            WITH active AS (
                                SELECT
                                    id,
                                    part_type,
                                    seq,
                                    started_at,
                                    status,
                                    output_data,
                                    content,
                                    extra_metadata ->> 'stream_state' AS stream_state
                                FROM conversation_parts
                                WHERE conversation_id = :conversation_id
                                  AND replaced_at IS NULL
                            ),
                            type_rows AS (
                                SELECT part_type, count(*)::int AS count, max(started_at) AS latest
                                FROM active
                                GROUP BY part_type
                            ),
                            type_summary AS (
                                SELECT
                                    COALESCE(jsonb_object_agg(part_type, count), '{}'::jsonb) AS type_counts,
                                    COALESCE(sum(count), 0)::int AS total,
                                    max(latest) AS latest_time
                                FROM type_rows
                            ),
                            aggregate_summary AS (
                                SELECT
                                    max(seq) AS max_seq,
                                    count(*) FILTER (
                                        WHERE part_type = :agent_text_type
                                          AND (status = 'streaming' OR stream_state = 'streaming')
                                    )::int AS streaming_text_count,
                                    md5(COALESCE(string_agg(
                                        concat(
                                            id,
                                            CAST(:field_separator AS text),
                                            COALESCE(seq::text, ''),
                                            CAST(:field_separator AS text),
                                            COALESCE(status, ''),
                                            CAST(:field_separator AS text),
                                            COALESCE(stream_state, ''),
                                            CAST(:field_separator AS text),
                                            octet_length(COALESCE(content, ''))::text,
                                            CAST(:field_separator AS text),
                                            md5(COALESCE(content, ''))
                                        ),
                                        CAST(:row_separator AS text)
                                        ORDER BY seq ASC, id ASC
                                    ) FILTER (
                                        WHERE part_type = :agent_text_type
                                          AND (status = 'streaming' OR stream_state = 'streaming')
                                    ), '')) AS streaming_text_signature,
                                    count(*) FILTER (
                                        WHERE part_type = ANY(CAST(:execution_request_types AS text[]))
                                          AND status = ANY(CAST(:pending_statuses AS text[]))
                                    )::int AS pending_execution_count
                                FROM active
                            ),
                            pending_summary AS (
                                SELECT COALESCE(jsonb_agg(
                                    jsonb_build_object(
                                        'id', id,
                                        'seq', seq,
                                        'status', status,
                                        'output_data', output_data
                                    )
                                    ORDER BY seq IS NULL, seq ASC, id ASC
                                ) FILTER (
                                    WHERE part_type = ANY(CAST(:execution_request_types AS text[]))
                                      AND status = ANY(CAST(:pending_statuses AS text[]))
                                ), '[]'::jsonb) AS pending_rows
                                FROM active
                            )
                            SELECT
                                type_summary.type_counts,
                                type_summary.total,
                                type_summary.latest_time,
                                aggregate_summary.max_seq,
                                aggregate_summary.streaming_text_count,
                                aggregate_summary.streaming_text_signature,
                                aggregate_summary.pending_execution_count,
                                pending_summary.pending_rows,
                                ("""  # noqa: S608  # QRY-5[module-constant]: PENDING_ROOT_WAKE_SQL is a module SQL constant; conversation_id is bound
                                + PENDING_ROOT_WAKE_SQL
                                + """) AS pending_collaboration
                            FROM type_summary
                            CROSS JOIN aggregate_summary
                            CROSS JOIN pending_summary
                            """
                            ),
                            {
                                "conversation_id": conversation_id,
                                "agent_text_type": AGENT_TEXT_PART_TYPE,
                                "execution_request_types": list(EXECUTION_REQUEST_PART_TYPES),
                                "pending_statuses": list(PENDING_EXECUTION_STATUSES),
                                "field_separator": CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
                                "row_separator": CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
                            },
                        )
                    )
                    .mappings()
                    .one()
                )

                type_counts = {
                    str(part_type): int(count)
                    for part_type, count in (row["type_counts"] or {}).items()
                    if part_type is not None
                }
                streaming_text_count = int(row["streaming_text_count"] or 0)
                pending_execution_count = int(row["pending_execution_count"] or 0)
                pending_signature = None
                if pending_execution_count:
                    pending_rows = [
                        SimpleNamespace(
                            id=part.get("id"),
                            seq=part.get("seq"),
                            status=part.get("status"),
                            output_data=part.get("output_data"),
                        )
                        for part in (row["pending_rows"] or [])
                        if isinstance(part, dict)
                    ]
                    pending_signature = pending_execution_signature(pending_rows)

                return {
                    "type_counts": type_counts,
                    "total": int(row["total"] or 0),
                    "latest_time": row["latest_time"],
                    "max_seq": row["max_seq"],
                    "streaming_text_count": streaming_text_count,
                    "streaming_text_signature": row["streaming_text_signature"] if streaming_text_count else None,
                    "pending_execution_count": pending_execution_count,
                    "pending_execution_signature": pending_signature,
                    "pending_collaboration": row["pending_collaboration"],
                }
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get conversation parts stats for {conversation_id}")
            raise

    async def has_pending_root_wake(self, conversation_id: str, *, session: AsyncSession | None = None) -> bool:
        # allow[QRY-5/formatted-sql:module-constant]: PENDING_ROOT_WAKE_SQL is a literal module SQL constant
        statement = text("SELECT " + PENDING_ROOT_WAKE_SQL)
        async with session_scope(self.db, session) as scoped:
            return bool(await scoped.scalar(statement, {"conversation_id": conversation_id}))

    async def get_conversation_stream_change_token(
        self, conversation_id: str, *, recovery_snapshot: str | None = None, session: AsyncSession | None = None
    ) -> ConversationChangeToken | None:
        """Return cheap scalar fields that change when stream change state may need a refresh."""

        recovery_changed_sql = (
            ", EXISTS (" + RECOVERY_CHANGE_IDS_SQL + ") AS recovery_changed " if recovery_snapshot is not None else " "
        )
        try:
            async with session_scope(self.db, session) as scoped:
                row = (
                    (
                        await scoped.execute(
                            text(
                                "SELECT c.replay_version, c.updated_at, "  # noqa: S608  # QRY-5[module-constant]: RECOVERY_CHANGE_IDS_SQL module constant
                                "       (SELECT cr.updated_at FROM conversation_runs cr "
                                "        WHERE cr.conversation_id = c.id "
                                "        ORDER BY cr.updated_at DESC, cr.id DESC LIMIT 1) AS runs_updated_at, "
                                "       (SELECT max(cm.updated_at) FROM conversation_markers cm "
                                "        WHERE cm.conversation_id = c.id) AS markers_updated_at, "
                                "("
                                + PENDING_ROOT_WAKE_SQL
                                + ") AS pending_collaboration"
                                + recovery_changed_sql
                                + "FROM conversations c WHERE c.id = :conversation_id"
                            ),
                            {
                                "conversation_id": conversation_id,
                                **({"snapshot": recovery_snapshot} if recovery_snapshot is not None else {}),
                            },
                        )
                    )
                    .mappings()
                    .first()
                )
                return cast(ConversationChangeToken, dict(row)) if row is not None else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get conversation stream change token for {conversation_id}")
            raise
