"""Drop the last five tenant label columns from tenant-database tables (CQ-036, rulebook DATA-4).

A tenant database is the tenant: its name is the tenant name. These columns repeated that name on every row:

- ``scheduled_jobs.tenant_id``: the unique key ``(tenant_id, job_type)`` becomes ``(job_type)``, the key the
  bootstrap, the repair endpoint and the topic settings now upsert on. ``idx_scheduled_jobs_tenant_id`` goes.
- ``client_request_cancellation_fences.tenant_id``: ``uq_client_request_cancellation_scope`` is rebuilt without it
  (built concurrently under a temporary name, then renamed), and the exact-scope check no longer names it. A
  fence's id still hashes the tenant, so a fence prepared for one tenant never matches another tenant's scope.
- ``evaluation_request_receipts.tenant_id``: the primary key becomes ``(owner_user_id, idempotency_key)``.
  ``retain_evaluation_request`` loses its tenant argument; the capture and immutability triggers follow.
- ``principal_display_profiles.tenant_name``: the primary key becomes ``(principal_id, scope_partition_key)``.
- ``conversation_runs.retained_stop_tenant_id``: the generated copy of ``extra_metadata.retained_stop.tenant_id``
  is dropped. The Stop intent keeps the key, and the application still checks it against the caller.

Each rebuilt key is checked before anything changes: if two rows differ only by tenant label (possible only after a
restore under another name), the upgrade stops and names every table that needs cleanup
(``scripts/audit_tenant_labels.py`` lists the labels that do not match the database) instead of picking a winner.

The downgrade restores the columns filled with ``current_database()``, the value every row had, and restores the
old keys, functions and indexes.

``backward_compatible = False``: the previous release writes these columns and upserts on the old keys.
"""

from alembic import op
import sqlalchemy as sa

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0483_drop_tenant_columns"
down_revision = "0484_agent_skill_artifact_archived_at"
branch_labels = None
depends_on = None
backward_compatible = False

_FENCE_SCOPE = "uq_client_request_cancellation_scope"
_FENCE_SCOPE_NEXT = "uq_client_request_cancellation_scope_next"
_FENCE_EXACT_SCOPE = "ck_client_request_fence_exact_scope"
_FENCE_EXACT_SCOPE_SQL = (
    "user_id <> '' AND user_id = btrim(user_id) "
    "AND client_call_id <> '' AND client_call_id = btrim(client_call_id) "
    "AND (scope_partition_key IS NULL "
    "OR (scope_partition_key <> '' AND scope_partition_key = btrim(scope_partition_key)))"
)

# (table, columns of the rebuilt key) checked for rows that would collide once the tenant label is gone.
_REBUILT_KEYS = (
    ("scheduled_jobs", "job_type"),
    (
        "client_request_cancellation_fences",
        "user_id, COALESCE(scope_partition_key, ''), authorization_scope_key, client_call_id",
    ),
    ("evaluation_request_receipts", "owner_user_id, idempotency_key"),
    ("principal_display_profiles", "principal_id, scope_partition_key"),
)


def _retain_evaluation_request_sql(with_tenant: bool) -> str:
    tenant_param = "p_tenant text," if with_tenant else ""
    tenant_missing = "p_tenant IS NULL OR p_tenant='' OR " if with_tenant else ""
    columns = "tenant_id,owner_user_id" if with_tenant else "owner_user_id"
    values = "p_tenant,p_owner" if with_tenant else "p_owner"
    tenant_match = "tenant_id=p_tenant AND " if with_tenant else ""
    return f"""CREATE OR REPLACE FUNCTION retain_evaluation_request(
        {tenant_param}p_owner text,p_key text,p_fingerprint text,p_run text
    ) RETURNS void LANGUAGE plpgsql AS $$
    DECLARE retained evaluation_request_receipts%ROWTYPE;
    BEGIN
        IF {tenant_missing}p_owner IS NULL OR p_owner='' OR p_key IS NULL
           OR p_fingerprint IS NULL OR p_run IS NULL THEN
            RAISE EXCEPTION 'Accepted evaluation request evidence is incomplete' USING ERRCODE='23514';
        END IF;
        IF NOT EXISTS(SELECT FROM evaluation_runs WHERE id=p_run AND owner_user_id=p_owner) THEN
            RAISE EXCEPTION 'Accepted evaluation request owner does not match its run' USING ERRCODE='23514';
        END IF;
        INSERT INTO evaluation_request_receipts({columns},idempotency_key,request_fingerprint,run_id)
            VALUES({values},p_key,p_fingerprint,p_run) ON CONFLICT DO NOTHING;
        SELECT * INTO retained FROM evaluation_request_receipts
            WHERE {tenant_match}owner_user_id=p_owner AND idempotency_key=p_key;
        IF NOT FOUND OR retained.run_id IS DISTINCT FROM p_run
           OR retained.request_fingerprint IS DISTINCT FROM p_fingerprint THEN
            RAISE EXCEPTION 'Accepted evaluation request conflicts with retained evidence' USING ERRCODE='23514';
        END IF;
    END $$"""


def _capture_evaluation_request_sql(with_tenant: bool) -> str:
    tenant_arg = "COALESCE(NULLIF(NEW.metadata->>'tenant_id', ''), current_database()), " if with_tenant else ""
    return f"""CREATE OR REPLACE FUNCTION capture_evaluation_request() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.metadata->>'idempotency_key' LIKE 'evaluation:create:%' THEN
            PERFORM retain_evaluation_request(
                {tenant_arg}NEW.created_by_user_id,
                substr(NEW.metadata->>'idempotency_key',19),
                NEW.metadata->'config'->>'request_fingerprint', NEW.metadata->'config'->>'run_id');
        END IF;
        RETURN NEW;
    END $$"""


def _protect_evaluation_request_sql(with_tenant: bool) -> str:
    new = "NEW.tenant_id," if with_tenant else ""
    old = "OLD.tenant_id," if with_tenant else ""
    return f"""CREATE OR REPLACE FUNCTION protect_evaluation_request() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP='DELETE' THEN
            RAISE EXCEPTION 'Accepted evaluation request receipts cannot be deleted' USING ERRCODE='23514';
        END IF;
        IF ({new}NEW.owner_user_id,NEW.idempotency_key,NEW.request_fingerprint,NEW.created_at)
           IS DISTINCT FROM ({old}OLD.owner_user_id,OLD.idempotency_key,OLD.request_fingerprint,OLD.created_at)
           OR OLD.cancel_requested AND NOT NEW.cancel_requested
           OR NEW.run_id IS DISTINCT FROM OLD.run_id AND NOT (
               OLD.run_id IS NOT NULL AND NEW.run_id IS NULL
               AND NOT EXISTS(SELECT FROM evaluation_runs WHERE id=OLD.run_id)) THEN
            RAISE EXCEPTION 'Accepted evaluation request receipts are immutable' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END $$"""


def _require_unique_rebuilt_keys() -> None:
    connection = op.get_bind()
    colliding = [
        table
        for table, columns in _REBUILT_KEYS
        if connection.execute(
            sa.text(f"SELECT 1 FROM {table} GROUP BY {columns} HAVING count(*) > 1 LIMIT 1")  # noqa: S608  # QRY-5[literal-fragment]: table and columns are module constants
        ).first()
        is not None
    ]
    if colliding:
        raise RuntimeError(
            f"0483 drops the tenant label from {', '.join(colliding)}, but rows there differ only by that label; "
            "delete the rows whose label is not this database's name (scripts/audit_tenant_labels.py), then rerun"
        )


def _swap_primary_key(table: str, columns: str) -> None:
    """Replace ``<table>_pkey`` with one over ``columns``, building its index without blocking writers."""
    next_index = f"{table}_pkey_next"
    create_index_concurrently(next_index, f"CREATE UNIQUE INDEX CONCURRENTLY {next_index} ON {table} ({columns})")
    op.execute(
        f"ALTER TABLE {table} DROP CONSTRAINT {table}_pkey, "
        f"ADD CONSTRAINT {table}_pkey PRIMARY KEY USING INDEX {next_index}"
    )


def upgrade() -> None:
    _require_unique_rebuilt_keys()

    create_index_concurrently(
        "uq_scheduled_jobs_job_type",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_scheduled_jobs_job_type ON scheduled_jobs (job_type)",
    )
    op.execute(
        "ALTER TABLE scheduled_jobs DROP CONSTRAINT uq_scheduled_jobs_tenant_id_job_type, "
        "ADD CONSTRAINT uq_scheduled_jobs_job_type UNIQUE USING INDEX uq_scheduled_jobs_job_type"
    )
    drop_index_concurrently("idx_scheduled_jobs_tenant_id")
    op.execute("ALTER TABLE scheduled_jobs DROP COLUMN tenant_id")

    create_index_concurrently(
        _FENCE_SCOPE_NEXT,
        f"CREATE UNIQUE INDEX CONCURRENTLY {_FENCE_SCOPE_NEXT} ON client_request_cancellation_fences "
        "(user_id, COALESCE(scope_partition_key, ''), authorization_scope_key, client_call_id)",
    )
    drop_index_concurrently(_FENCE_SCOPE)
    op.execute(f"ALTER INDEX {_FENCE_SCOPE_NEXT} RENAME TO {_FENCE_SCOPE}")
    op.execute(
        f"ALTER TABLE client_request_cancellation_fences DROP CONSTRAINT {_FENCE_EXACT_SCOPE}, "
        f"ADD CONSTRAINT {_FENCE_EXACT_SCOPE} CHECK ({_FENCE_EXACT_SCOPE_SQL}), "
        "DROP COLUMN tenant_id"
    )

    op.execute(_retain_evaluation_request_sql(with_tenant=False))
    op.execute(_capture_evaluation_request_sql(with_tenant=False))
    op.execute(_protect_evaluation_request_sql(with_tenant=False))
    op.execute("DROP FUNCTION retain_evaluation_request(text,text,text,text,text)")
    _swap_primary_key("evaluation_request_receipts", "owner_user_id, idempotency_key")
    op.execute("ALTER TABLE evaluation_request_receipts DROP CONSTRAINT ck_eval_request_tenant, DROP COLUMN tenant_id")

    _swap_primary_key("principal_display_profiles", "principal_id, scope_partition_key")
    op.execute("ALTER TABLE principal_display_profiles DROP COLUMN tenant_name")

    op.execute("ALTER TABLE conversation_runs DROP COLUMN retained_stop_tenant_id")


def downgrade() -> None:
    op.execute(
        "ALTER TABLE conversation_runs ADD COLUMN retained_stop_tenant_id text "
        "GENERATED ALWAYS AS ((extra_metadata -> 'retained_stop') ->> 'tenant_id') STORED"
    )

    op.execute("ALTER TABLE principal_display_profiles ADD COLUMN tenant_name text NOT NULL DEFAULT current_database()")
    op.execute("ALTER TABLE principal_display_profiles ALTER COLUMN tenant_name DROP DEFAULT")
    _swap_primary_key("principal_display_profiles", "tenant_name, principal_id, scope_partition_key")

    op.execute(
        "ALTER TABLE evaluation_request_receipts "
        "ADD COLUMN tenant_id varchar(255) NOT NULL DEFAULT current_database(), "
        "ADD CONSTRAINT ck_eval_request_tenant CHECK (length(tenant_id)>0)"
    )
    op.execute("ALTER TABLE evaluation_request_receipts ALTER COLUMN tenant_id DROP DEFAULT")
    _swap_primary_key("evaluation_request_receipts", "tenant_id, owner_user_id, idempotency_key")
    op.execute(_retain_evaluation_request_sql(with_tenant=True))
    op.execute(_capture_evaluation_request_sql(with_tenant=True))
    op.execute(_protect_evaluation_request_sql(with_tenant=True))
    op.execute("DROP FUNCTION retain_evaluation_request(text,text,text,text)")

    op.execute(
        "ALTER TABLE client_request_cancellation_fences "
        "ADD COLUMN tenant_id varchar(255) NOT NULL DEFAULT current_database()"
    )
    op.execute("ALTER TABLE client_request_cancellation_fences ALTER COLUMN tenant_id DROP DEFAULT")
    op.execute(
        f"ALTER TABLE client_request_cancellation_fences DROP CONSTRAINT {_FENCE_EXACT_SCOPE}, "
        f"ADD CONSTRAINT {_FENCE_EXACT_SCOPE} CHECK (tenant_id <> '' AND tenant_id = btrim(tenant_id) "
        f"AND {_FENCE_EXACT_SCOPE_SQL})"
    )
    create_index_concurrently(
        _FENCE_SCOPE_NEXT,
        f"CREATE UNIQUE INDEX CONCURRENTLY {_FENCE_SCOPE_NEXT} ON client_request_cancellation_fences "
        "(tenant_id, user_id, COALESCE(scope_partition_key, ''), authorization_scope_key, client_call_id)",
    )
    drop_index_concurrently(_FENCE_SCOPE)
    op.execute(f"ALTER INDEX {_FENCE_SCOPE_NEXT} RENAME TO {_FENCE_SCOPE}")

    op.execute("ALTER TABLE scheduled_jobs ADD COLUMN tenant_id varchar(255) NOT NULL DEFAULT current_database()")
    op.execute("ALTER TABLE scheduled_jobs ALTER COLUMN tenant_id DROP DEFAULT")
    create_index_concurrently(
        "idx_scheduled_jobs_tenant_id",
        "CREATE INDEX CONCURRENTLY idx_scheduled_jobs_tenant_id ON scheduled_jobs (tenant_id)",
    )
    op.execute(
        "ALTER TABLE scheduled_jobs DROP CONSTRAINT uq_scheduled_jobs_job_type, "
        "ADD CONSTRAINT uq_scheduled_jobs_tenant_id_job_type UNIQUE (tenant_id, job_type)"
    )
