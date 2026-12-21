"""Promote the JSONB keys used for filtering, uniqueness and locking to generated columns (CQ-034, rulebook DATA-3).

Each promoted key becomes a ``GENERATED ALWAYS AS (...) STORED`` column computed from the JSONB document, so the
column cannot drift from the key that writers still set. Queries, indexes and constraints use the typed column:

- ``batch_jobs.operation`` (string values only) / ``batch_jobs.idempotency_key`` from ``metadata``; ``operation``
  gets a CHECK, and the
  idempotency unique index and every operation-filtered index move onto the columns.
- ``tools.revision`` from ``extra_metadata->>'version'`` (missing or not a positive integer reads as 1, as the
  readers' ``COALESCE(...::int, 1)`` did), the optimistic-lock version, as on agents, skills and artifacts.
- ``conversation_runs.agent_id`` and the ``retained_stop`` intent (``job_id``, ``tenant_id``, ``authority``,
  ``requested_by``, ``scope_partition_key`` plus whether that key is present, ``started_at`` as its ISO text).

Adding a stored generated column rewrites its table once under ACCESS EXCLUSIVE. The replaced batch_jobs indexes are
then built ``CONCURRENTLY`` under a temporary ``_v2`` name, the expression index is dropped concurrently and the new
one takes its name, so the idempotency unique index never has a gap. No stored value changes; downgrade drops the
columns (which drops their indexes) and rebuilds the expression indexes online.
"""

from alembic import op
import sqlalchemy as sa

from migrations import online_index_v1

revision = "0476_promote_jsonb_keys"
down_revision = "0463_goal_timestamptz"
branch_labels = None
depends_on = None
backward_compatible = True

_INTERACTIVE = (
    "'artifact_action_follow_up', 'background_completion_follow_up', 'child_message_wake', 'goal_check_now', "
    "'question_answer_follow_up', 'slack_turn', 'teams_turn'"
)


def _indexes(operation: str, idempotency_key: str) -> tuple[tuple[str, str], ...]:
    """The batch_jobs indexes that read the promoted keys, over ``operation``/``idempotency_key`` expressions."""
    return (
        (
            "idx_batch_jobs_queued_dispatch_priority",
            "CREATE INDEX CONCURRENTLY {name} ON batch_jobs "
            f"((metadata ->> 'tenant_id'), (CASE WHEN {operation} IN ({_INTERACTIVE}) THEN 0 ELSE 1 END), "
            "created_at, id) INCLUDE (run_after) WHERE status = 'queued'",
        ),
        (
            "idx_teams_turn_pending_thread",
            "CREATE INDEX CONCURRENTLY {name} ON batch_jobs "
            "(((metadata -> 'config') ->> 'thread_id'), created_at, id) "
            f"WHERE {operation} = 'teams_turn' AND status IN ('queued', 'processing')",
        ),
        (
            "idx_batch_jobs_delegated_children",
            "CREATE INDEX CONCURRENTLY {name} ON batch_jobs "
            "(((metadata -> 'config') ->> 'conversation_id'), ((metadata -> 'config') ->> 'parent_call_id')) "
            f"WHERE {operation} IN ('sub_agent_async', 'tool_async')",
        ),
        (
            "idx_batch_jobs_pending_root_wake",
            "CREATE INDEX CONCURRENTLY {name} ON batch_jobs "
            "(((metadata -> 'config') ->> 'conversation_id')) WHERE status IN ('queued', 'processing') "
            f"AND {operation} IN ('background_completion_follow_up', 'child_message_wake')",
        ),
        (
            "idx_batch_jobs_agent_message_source",
            "CREATE INDEX CONCURRENTLY {name} ON batch_jobs "
            "(((metadata -> 'config') ->> 'source_conversation_id'), ((metadata -> 'config') ->> 'source_call_id')) "
            f"WHERE {operation} = 'agent_message_wake'",
        ),
        (
            "idx_batch_jobs_pending_agent_message",
            "CREATE INDEX CONCURRENTLY {name} ON batch_jobs "
            "(((metadata -> 'config') ->> 'conversation_id')) "
            f"WHERE {operation} = 'agent_message_wake' AND status IN ('queued', 'processing')",
        ),
        (
            "idx_batch_jobs_idempotency_key",
            "CREATE UNIQUE INDEX CONCURRENTLY {name} ON batch_jobs "
            f"(COALESCE(created_by_user_id, ''), COALESCE(metadata ->> 'tenant_id', ''), ({idempotency_key})) "
            f"WHERE {idempotency_key} IS NOT NULL",
        ),
        (
            "idx_batch_jobs_owner_tenant_operation_created_at",
            "CREATE INDEX CONCURRENTLY {name} ON batch_jobs "
            f"(created_by_user_id, (metadata ->> 'tenant_id'), ({operation}), created_at DESC)",
        ),
    )


_RUN_COLUMNS = (
    ("agent_id", "text", "extra_metadata ->> 'agent_id'"),
    ("retained_stop_job_id", "text", "(extra_metadata -> 'retained_stop') ->> 'job_id'"),
    ("retained_stop_tenant_id", "text", "(extra_metadata -> 'retained_stop') ->> 'tenant_id'"),
    ("retained_stop_authority", "text", "(extra_metadata -> 'retained_stop') ->> 'authority'"),
    ("retained_stop_requested_by", "text", "(extra_metadata -> 'retained_stop') ->> 'requested_by'"),
    ("retained_stop_scope_partition_key", "text", "(extra_metadata -> 'retained_stop') ->> 'scope_partition_key'"),
    (
        "retained_stop_has_scope_partition_key",
        "boolean",
        "COALESCE((extra_metadata -> 'retained_stop') ? 'scope_partition_key', false)",
    ),
    ("retained_stop_started_at", "text", "(extra_metadata -> 'retained_stop') ->> 'started_at'"),
)

# A non-string JSON operation reads as NULL, so `operation IS NULL` also finds corrupt documents.
_OPERATION = "CASE WHEN jsonb_typeof(metadata -> 'operation') = 'string' THEN metadata ->> 'operation' END"
_OPERATION_CHECK = "operation IS NULL OR (operation <> '' AND length(operation) <= 255)"
_TOOL_REVISION = (
    "CASE WHEN (extra_metadata ->> 'version') ~ '^[1-9][0-9]{0,8}$' "
    "THEN (extra_metadata ->> 'version')::integer ELSE 1 END"
)


def _build(suffix: str, operation: str, idempotency_key: str) -> None:
    for name, statement in _indexes(operation, idempotency_key):
        online_index_v1.create_index_concurrently(name + suffix, statement.format(name=name + suffix))


def upgrade() -> None:
    bad = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(*) FROM batch_jobs WHERE metadata ->> 'operation' IS NOT NULL "
                "AND (metadata ->> 'operation' = '' OR length(metadata ->> 'operation') > 255)"
            )
        )
        .scalar_one()
    )
    if bad:
        raise RuntimeError(f"0476 adds CHECK ({_OPERATION_CHECK}); fix or clear {bad} batch_jobs row(s) first")

    op.execute(
        "ALTER TABLE batch_jobs "
        f"ADD COLUMN operation text GENERATED ALWAYS AS ({_OPERATION}) STORED, "
        "ADD COLUMN idempotency_key text GENERATED ALWAYS AS (metadata ->> 'idempotency_key') STORED, "
        f"ADD CONSTRAINT ck_batch_jobs_operation CHECK ({_OPERATION_CHECK})"
    )
    op.execute(
        f"ALTER TABLE tools ADD COLUMN revision integer GENERATED ALWAYS AS ({_TOOL_REVISION}) STORED, "
        "ADD CONSTRAINT ck_tools_revision CHECK (revision > 0)"
    )
    op.execute(
        "ALTER TABLE conversation_runs "
        + ", ".join(
            f"ADD COLUMN {name} {sql_type} GENERATED ALWAYS AS ({expression}) STORED"
            for name, sql_type, expression in _RUN_COLUMNS
        )
    )

    _build("_v2", "operation", "idempotency_key")
    for name, _statement in _indexes("", ""):
        online_index_v1.drop_index_concurrently(name)
        op.execute(f"ALTER INDEX {name}_v2 RENAME TO {name}")


def downgrade() -> None:
    op.execute("ALTER TABLE conversation_runs " + ", ".join(f"DROP COLUMN {name}" for name, _t, _e in _RUN_COLUMNS))
    op.execute("ALTER TABLE tools DROP COLUMN revision")
    op.execute("ALTER TABLE batch_jobs DROP COLUMN idempotency_key, DROP COLUMN operation")
    _build("", "(metadata ->> 'operation')", "(metadata ->> 'idempotency_key')")
