"""Connection-owned recovery rows backed by a complete transactional change index."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from sqlalchemy import String, any_, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY

from framework.database.base import ConversationPartData, ConversationRunData, ExecutionMetricData
from framework.database.migration_models import ConversationRun, ExecutionMetric
from framework.utils.db_session import session_scope

if TYPE_CHECKING:
    from framework.database.postgresql import PostgreSQLDatabase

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


class _ConversationRecoveryMixin:
    async def get_conversation_recovery_source(
        self, conversation_id: str, previous: ConversationRecoverySource | None = None
    ) -> ConversationRecoverySource:
        """Read changed bodies and deletion identities in one repeatable-read snapshot.

        This is not a process/global response cache: the stream owns this state and
        reprojects it using current grants, privacy, citations, runs and warnings.
        """
        db = cast("PostgreSQLDatabase", self)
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
                await db.get_conversation_parts(
                    conversation_id,
                    part_ids=part_ids,
                    omit_summarized_tool_output=True,
                    hydrate_trace_payloads=False,
                    session=session,
                )
                if part_ids is None or part_ids
                else []
            )
            query = db._conversation_metrics_query(conversation_id)
            if metric_ids is not None:
                query = query.where(
                    ExecutionMetric.id == any_(bindparam("recovery_metric_ids", metric_ids, type_=ARRAY(String)))
                )
            metrics = (
                [db._execution_metric_to_data(row) for row in (await session.execute(query)).scalars()]
                if metric_ids is None or metric_ids
                else []
            )
            run_query = db._conversation_runs_query(conversation_id, limit=None)
            if run_ids is not None:
                run_query = run_query.where(
                    ConversationRun.id == any_(bindparam("recovery_run_ids", run_ids, type_=ARRAY(String)))
                )
            runs = (
                [db._conversation_run_to_data(row) for row in (await session.execute(run_query)).scalars()]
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
                {}
                if previous is None
                else {key: value for key, value in previous.runs.items() if key not in changed_runs}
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
            refreshed = {part.id: part for part in await db._hydrate_trace_phase_payloads(session, hydrate)}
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
