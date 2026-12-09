"""Drop the tenant label that four tenant-database stores used to select rows (CQ-036, rulebook DATA-4).

A tenant database is the tenant: its name is the tenant name. ``cached_results.tenant_id``,
``scheduled_job_executions.tenant_id``, ``slack_oauth_states.tenant_id`` and the ``tenant_id`` key of
``batch_jobs.metadata`` repeated that name on every row, and reads filtered on it.

- ``cached_results``: reads matched ``tenant_id`` to the bound tenant, so a row with a NULL or different label was
  never served. The upgrade deletes those rows first, which keeps the set of servable cache entries unchanged.
- ``scheduled_job_executions``: the active-execution index is rebuilt as ``(status, started_at)``.
- ``slack_oauth_states``: the column is dropped; the state row lives in the tenant's own database.
- ``batch_jobs``: six indexes led with or included ``metadata->>'tenant_id'``. Each gets a replacement without it
  (built concurrently before the old one is dropped). New code no longer writes the key; keys already stored on
  existing rows are left in place and nothing reads them. The owner idempotency index becomes unique on
  ``(owner, idempotency_key)``; the upgrade stops with a named error if two rows of one owner share a key under
  different labels (only possible after a restore under another name), rather than leaving an invalid index.
- ``capture_evaluation_request`` (migration 0419) keyed accepted evaluation receipts by ``metadata->>'tenant_id'``;
  it now falls back to ``current_database()``, the same value, for jobs written without the key.

Irreversible for the three columns: the labels are discarded. The downgrade restores them filled with
``current_database()``, which is the value every surviving row had, and restores the old indexes.

``backward_compatible = False``: the previous release writes and filters these columns and the metadata key.
"""

from alembic import op
import sqlalchemy as sa

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0479_drop_tenant_labels"
down_revision = "0471_exact_execution_metric_cost"
branch_labels = None
depends_on = None
backward_compatible = False

_ACTIVE_EXECUTIONS = "idx_scheduled_job_executions_active_started"
_QUEUE_ORDER = (
    "(CASE WHEN operation IN ('artifact_action_follow_up', 'background_completion_follow_up', "
    "'child_message_wake', 'goal_check_now', 'question_answer_follow_up', 'slack_turn', 'teams_turn') "
    "THEN 0 ELSE 1 END)"
)

# (old name, old DDL, new name, new DDL) for every batch_jobs index keyed on metadata->>'tenant_id'.
_BATCH_INDEXES = (
    (
        "idx_batch_jobs_queued_dispatch_priority",
        "CREATE INDEX CONCURRENTLY idx_batch_jobs_queued_dispatch_priority ON batch_jobs "
        f"((metadata->>'tenant_id'), {_QUEUE_ORDER}, created_at, id) INCLUDE (run_after) WHERE status='queued'",
        "idx_batch_jobs_queued_dispatch_order",
        "CREATE INDEX CONCURRENTLY idx_batch_jobs_queued_dispatch_order ON batch_jobs "
        f"({_QUEUE_ORDER}, created_at, id) INCLUDE (run_after) WHERE status='queued'",
    ),
    (
        "idx_batch_jobs_idempotency_key",
        "CREATE UNIQUE INDEX CONCURRENTLY idx_batch_jobs_idempotency_key ON batch_jobs "
        "(COALESCE(created_by_user_id, ''), COALESCE(metadata->>'tenant_id', ''), idempotency_key) "
        "WHERE idempotency_key IS NOT NULL",
        "uq_batch_jobs_owner_idempotency_key",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_batch_jobs_owner_idempotency_key ON batch_jobs "
        "(COALESCE(created_by_user_id, ''), idempotency_key) "
        "WHERE idempotency_key IS NOT NULL",
    ),
    (
        "idx_batch_jobs_provider_poll_available",
        "CREATE INDEX CONCURRENTLY idx_batch_jobs_provider_poll_available ON batch_jobs "
        "((metadata->>'tenant_id'), provider_poll_lease_expires_at, created_at) "
        "WHERE status = 'submitted' AND metadata ? 'provider_batch'",
        "idx_batch_jobs_provider_poll_due",
        "CREATE INDEX CONCURRENTLY idx_batch_jobs_provider_poll_due ON batch_jobs "
        "(provider_poll_lease_expires_at, created_at) WHERE status = 'submitted' AND metadata ? 'provider_batch'",
    ),
    (
        "idx_batch_jobs_tenant_status_created_at",
        "CREATE INDEX CONCURRENTLY idx_batch_jobs_tenant_status_created_at ON batch_jobs "
        "((metadata->>'tenant_id'), status, created_at) INCLUDE (run_after)",
        "idx_batch_jobs_status_created_at",
        "CREATE INDEX CONCURRENTLY idx_batch_jobs_status_created_at ON batch_jobs "
        "(status, created_at) INCLUDE (run_after)",
    ),
    (
        "idx_batch_jobs_owner_tenant_created_at",
        "CREATE INDEX CONCURRENTLY idx_batch_jobs_owner_tenant_created_at ON batch_jobs "
        "(created_by_user_id, (metadata->>'tenant_id'), created_at DESC)",
        "idx_batch_jobs_owner_created_at",
        "CREATE INDEX CONCURRENTLY idx_batch_jobs_owner_created_at ON batch_jobs (created_by_user_id, created_at DESC)",
    ),
    (
        "idx_batch_jobs_owner_tenant_operation_created_at",
        "CREATE INDEX CONCURRENTLY idx_batch_jobs_owner_tenant_operation_created_at ON batch_jobs "
        "(created_by_user_id, (metadata->>'tenant_id'), (operation), created_at DESC)",
        "idx_batch_jobs_owner_operation_created_at",
        "CREATE INDEX CONCURRENTLY idx_batch_jobs_owner_operation_created_at ON batch_jobs "
        "(created_by_user_id, (operation), created_at DESC)",
    ),
)


def _capture_evaluation_request_sql(tenant: str) -> str:
    return f"""CREATE OR REPLACE FUNCTION capture_evaluation_request() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.metadata->>'idempotency_key' LIKE 'evaluation:create:%' THEN
            PERFORM retain_evaluation_request(
                {tenant}, NEW.created_by_user_id,
                substr(NEW.metadata->>'idempotency_key',19),
                NEW.metadata->'config'->>'request_fingerprint', NEW.metadata->'config'->>'run_id');
        END IF;
        RETURN NEW;
    END $$"""


def _require_unique_owner_idempotency_keys() -> None:
    duplicate = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT COALESCE(created_by_user_id, '') AS owner, idempotency_key AS key "
                "FROM batch_jobs WHERE idempotency_key IS NOT NULL "
                "GROUP BY 1, 2 HAVING count(*) > 1 LIMIT 1"
            )
        )
        .first()
    )
    if duplicate is not None:
        raise RuntimeError(
            "batch_jobs has two jobs of one owner with the same idempotency key under different tenant labels; "
            "delete the job that does not belong to this database (scripts/audit_tenant_labels.py), then rerun"
        )


def upgrade() -> None:
    _require_unique_owner_idempotency_keys()
    op.execute(_capture_evaluation_request_sql("COALESCE(NULLIF(NEW.metadata->>'tenant_id', ''), current_database())"))
    for _old, _old_ddl, new, new_ddl in _BATCH_INDEXES:
        create_index_concurrently(new, new_ddl)
    for old, _old_ddl, _new, _new_ddl in _BATCH_INDEXES:
        drop_index_concurrently(old)

    drop_index_concurrently("idx_cached_results_tenant_conversation")
    drop_index_concurrently("idx_scheduled_job_executions_tenant_id")
    drop_index_concurrently(_ACTIVE_EXECUTIONS)
    op.execute("DELETE FROM cached_results WHERE tenant_id IS DISTINCT FROM current_database()")
    op.execute("ALTER TABLE cached_results DROP COLUMN tenant_id")
    op.execute("ALTER TABLE scheduled_job_executions DROP COLUMN tenant_id")
    op.execute("ALTER TABLE slack_oauth_states DROP COLUMN tenant_id")
    create_index_concurrently(
        _ACTIVE_EXECUTIONS,
        f"CREATE INDEX CONCURRENTLY {_ACTIVE_EXECUTIONS} ON scheduled_job_executions (status, started_at) "
        "WHERE status IN ('queued', 'running')",
    )


def downgrade() -> None:
    drop_index_concurrently(_ACTIVE_EXECUTIONS)
    for table, nullable in (
        ("cached_results", True),
        ("scheduled_job_executions", False),
        ("slack_oauth_states", False),
    ):
        op.execute(f"ALTER TABLE {table} ADD COLUMN tenant_id varchar(255) DEFAULT current_database()")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN tenant_id DROP DEFAULT")
        if not nullable:
            op.execute(f"ALTER TABLE {table} ALTER COLUMN tenant_id SET NOT NULL")
    create_index_concurrently(
        "idx_cached_results_tenant_conversation",
        "CREATE INDEX CONCURRENTLY idx_cached_results_tenant_conversation "
        "ON cached_results (tenant_id, conversation_id)",
    )
    create_index_concurrently(
        "idx_scheduled_job_executions_tenant_id",
        "CREATE INDEX CONCURRENTLY idx_scheduled_job_executions_tenant_id ON scheduled_job_executions (tenant_id)",
    )
    create_index_concurrently(
        _ACTIVE_EXECUTIONS,
        f"CREATE INDEX CONCURRENTLY {_ACTIVE_EXECUTIONS} ON scheduled_job_executions "
        "(tenant_id, status, started_at) WHERE status IN ('queued', 'running')",
    )
    # Jobs written by this release carry no tenant key; label them so the previous release can find them.
    op.execute(
        "UPDATE batch_jobs SET metadata = jsonb_set(metadata, '{tenant_id}', to_jsonb(current_database()::text)) "
        "WHERE jsonb_typeof(metadata) = 'object' AND NOT metadata ? 'tenant_id'"
    )
    for old, old_ddl, _new, _new_ddl in _BATCH_INDEXES:
        create_index_concurrently(old, old_ddl)
    for _old, _old_ddl, new, _new_ddl in _BATCH_INDEXES:
        drop_index_concurrently(new)
    op.execute(_capture_evaluation_request_sql("NEW.metadata->>'tenant_id'"))
