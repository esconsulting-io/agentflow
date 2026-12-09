"""Give ``persistence_outbox`` typed claim and park state, and move its LLM-usage columns to their own table (CQ-033).

``last_error`` carried three things: the diagnostic text, the LLM-usage lease token (``llm-usage-claim:<uuid>``)
and the operator state (``retry_exhausted:``/``operator_retry:`` prefixes read back with ``LIKE``). It is now only
the diagnostic. The rest gets typed columns:

- ``state``: ``pending``, ``claimed`` (an LLM-usage lease is held), ``retry_exhausted`` or ``terminal``. A CHECK
  ties the two parked states to ``next_retry_at = 'infinity'``.
- ``claim_token``/``claimed_at``: the lease, set exactly when ``state = 'claimed'``.
- ``operator_retried_at``: when an operator retried a parked row (it parks again on its next failure).

The eleven ``usage_*`` columns only ever applied to ``record_llm_usage`` rows. They move, with their names and their
indexes, to ``persistence_outbox_llm_usage`` (one row per ``record_llm_usage`` outbox row, deleted with it), whose
unique index still collapses a repeated usage event.

Upgrade derives the state from the old prefixes. A lease held during the deploy keeps its token, and ``claimed_at``
becomes the migration time; the lease still ends at the row's ``next_retry_at``. Downgrade writes the prefixes and
the token back into ``last_error`` and the usage columns back onto the outbox.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from migrations import online_index_v1

revision = "0477_outbox_claim_state"
down_revision = "0479_drop_tenant_labels"
branch_labels = None
depends_on = None
backward_compatible = False

_STATES = ("pending", "claimed", "retry_exhausted", "terminal")
_PRINCIPAL_TYPES = ("human", "service", "system")
_CLAIM_PREFIX = "llm-usage-claim:"

# (name, type) for the columns that move; order matches the old table.
_USAGE_COLUMNS = (
    ("usage_event_key", sa.Text()),
    ("usage_tenant_name", sa.Text()),
    ("usage_user_id", sa.Text()),
    ("usage_principal_type", sa.Text()),
    ("usage_created_at", sa.DateTime(timezone=True)),
    ("usage_total_cost_usd", sa.Numeric()),
    ("usage_budget_period_start", sa.Date()),
    ("usage_budget_subject_key", sa.Text()),
    ("usage_attribution_subject_key", sa.Text()),
    ("usage_budget_operation_id", postgresql.UUID(as_uuid=True)),
    ("usage_budget_event_key", sa.Text()),
)
_USAGE_NAMES = ", ".join(name for name, _type in _USAGE_COLUMNS)


_USAGE_ROW = "handler = 'record_llm_usage' AND usage_event_key IS NOT NULL"
_OLD_USAGE_INDEXES = (
    (
        "uq_persistence_outbox_usage_event",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_persistence_outbox_usage_event ON persistence_outbox "
        f"(handler, usage_tenant_name, usage_event_key) WHERE {_USAGE_ROW}",
    ),
    (
        "persistence_outbox_usage_pending_idx",
        "CREATE INDEX CONCURRENTLY persistence_outbox_usage_pending_idx ON persistence_outbox "
        "(usage_created_at, usage_user_id) INCLUDE (usage_event_key, usage_principal_type, usage_total_cost_usd) "
        f"WHERE {_USAGE_ROW}",
    ),
    (
        "persistence_outbox_budget_recovery_idx",
        "CREATE INDEX CONCURRENTLY persistence_outbox_budget_recovery_idx ON persistence_outbox "
        "(usage_budget_period_start, usage_budget_operation_id, created_at) "
        "WHERE handler = 'record_llm_usage' AND usage_budget_operation_id IS NOT NULL",
    ),
    (
        "persistence_outbox_budget_activation_idx",
        "CREATE INDEX CONCURRENTLY persistence_outbox_budget_activation_idx ON persistence_outbox (created_at, id) "
        "WHERE handler = 'record_llm_usage' AND usage_budget_subject_key IS NULL",
    ),
)


def _quoted(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    op.add_column(
        "persistence_outbox", sa.Column("state", sa.Text(), nullable=False, server_default=sa.text("'pending'"))
    )
    op.add_column("persistence_outbox", sa.Column("claim_token", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("persistence_outbox", sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("persistence_outbox", sa.Column("operator_retried_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(f"""
        UPDATE persistence_outbox SET
            state = CASE
                WHEN next_retry_at = 'infinity'::timestamptz AND last_error LIKE 'retry_exhausted:%'
                    THEN 'retry_exhausted'
                WHEN next_retry_at = 'infinity'::timestamptz THEN 'terminal'
                WHEN last_error ~ '^{_CLAIM_PREFIX}[0-9a-f-]{{36}}$' THEN 'claimed'
                ELSE 'pending'
            END,
            claim_token = CASE
                WHEN next_retry_at <> 'infinity'::timestamptz AND last_error ~ '^{_CLAIM_PREFIX}[0-9a-f-]{{36}}$'
                    THEN CAST(substr(last_error, {len(_CLAIM_PREFIX) + 1}) AS uuid)
            END,
            claimed_at = CASE
                WHEN next_retry_at <> 'infinity'::timestamptz AND last_error ~ '^{_CLAIM_PREFIX}[0-9a-f-]{{36}}$'
                    THEN statement_timestamp()
            END,
            operator_retried_at = CASE WHEN last_error LIKE 'operator_retry:%' THEN statement_timestamp() END,
            last_error = CASE WHEN last_error LIKE '{_CLAIM_PREFIX}%' THEN NULL ELSE last_error END
        WHERE last_error IS NOT NULL OR next_retry_at = 'infinity'::timestamptz
    """)
    op.create_check_constraint("ck_persistence_outbox_state", "persistence_outbox", f"state IN ({_quoted(_STATES)})")
    op.create_check_constraint(
        "ck_persistence_outbox_claim",
        "persistence_outbox",
        "(state = 'claimed') = (claim_token IS NOT NULL) AND (claim_token IS NULL) = (claimed_at IS NULL)",
    )
    op.create_check_constraint(
        "ck_persistence_outbox_parked",
        "persistence_outbox",
        "(state IN ('retry_exhausted', 'terminal')) = (next_retry_at = 'infinity'::timestamptz)",
    )

    op.create_table(
        "persistence_outbox_llm_usage",
        sa.Column(
            "outbox_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("persistence_outbox.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        *(sa.Column(name, column_type, nullable=True) for name, column_type in _USAGE_COLUMNS),
        sa.CheckConstraint(
            f"usage_principal_type IN ({_quoted(_PRINCIPAL_TYPES)})", name="ck_persistence_outbox_llm_usage_principal"
        ),
    )
    op.execute(f"""
        INSERT INTO persistence_outbox_llm_usage (outbox_id, {_USAGE_NAMES})
        SELECT id, {_USAGE_NAMES} FROM persistence_outbox WHERE handler = 'record_llm_usage'
    """)
    _create_usage_indexes()
    for name, _type in _USAGE_COLUMNS:
        op.drop_column("persistence_outbox", name)


def _create_usage_indexes() -> None:
    op.create_index(
        "uq_persistence_outbox_llm_usage_event",
        "persistence_outbox_llm_usage",
        ["usage_tenant_name", "usage_event_key"],
        unique=True,
        postgresql_where=sa.text("usage_event_key IS NOT NULL"),
    )
    op.create_index(
        "persistence_outbox_llm_usage_pending_idx",
        "persistence_outbox_llm_usage",
        ["usage_created_at", "usage_user_id"],
        postgresql_include=["usage_event_key", "usage_principal_type", "usage_total_cost_usd"],
        postgresql_where=sa.text("usage_event_key IS NOT NULL"),
    )
    op.create_index(
        "persistence_outbox_llm_usage_budget_recovery_idx",
        "persistence_outbox_llm_usage",
        ["usage_budget_period_start", "usage_budget_operation_id"],
        postgresql_where=sa.text("usage_budget_operation_id IS NOT NULL"),
    )
    op.create_index(
        "persistence_outbox_llm_usage_budget_subject_idx",
        "persistence_outbox_llm_usage",
        ["usage_budget_subject_key"],
    )


def downgrade() -> None:
    for name, column_type in _USAGE_COLUMNS:
        op.add_column("persistence_outbox", sa.Column(name, column_type, nullable=True))
    op.execute(f"""
        UPDATE persistence_outbox outbox SET ({_USAGE_NAMES}) = (
            SELECT {_USAGE_NAMES} FROM persistence_outbox_llm_usage usage WHERE usage.outbox_id = outbox.id
        )
        WHERE outbox.handler = 'record_llm_usage'
    """)
    op.drop_table("persistence_outbox_llm_usage")
    # The downgrade rebuilds the old partial indexes online, after the copy above has committed.
    for name, statement in _OLD_USAGE_INDEXES:
        online_index_v1.create_index_concurrently(name, statement)

    op.execute(f"""
        UPDATE persistence_outbox SET last_error = CASE
            WHEN state = 'claimed' THEN '{_CLAIM_PREFIX}' || claim_token::text
            WHEN state = 'retry_exhausted' AND last_error NOT LIKE 'retry_exhausted:%'
                THEN 'retry_exhausted: ' || coalesce(last_error, '')
            WHEN state = 'terminal' AND last_error NOT LIKE 'terminal:%' THEN 'terminal: ' || coalesce(last_error, '')
            WHEN operator_retried_at IS NOT NULL AND last_error NOT LIKE 'operator_retry:%'
                THEN 'operator_retry: ' || coalesce(last_error, '')
            ELSE last_error
        END
        WHERE state <> 'pending' OR operator_retried_at IS NOT NULL
    """)
    op.drop_constraint("ck_persistence_outbox_parked", "persistence_outbox", type_="check")
    op.drop_constraint("ck_persistence_outbox_claim", "persistence_outbox", type_="check")
    op.drop_constraint("ck_persistence_outbox_state", "persistence_outbox", type_="check")
    for name in ("operator_retried_at", "claimed_at", "claim_token", "state"):
        op.drop_column("persistence_outbox", name)
