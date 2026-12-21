"""Bounded retry state and evidence lookup for interrupted maintenance claims.

Additive columns on the empty maintenance-claim table plus three lookup indexes. No claim is
released, completed, or expired here: reconciliation is an application decision
made from retained application evidence, never provider settlement or elapsed
time.

``failure_streak``/``retry_not_before`` bound repeated no-progress work for one
``(conversation, operation)``. ``reconcile_attempts`` counts how many
reconciliation passes have observed a claim without resolving it, so "parked
forever" is countable without granting anyone a timeout-based takeover.

The concurrent index on ``provider_attempt_transitions`` supports diagnostic
correlation from a claim token to terminal provider outcomes. Those outcomes
make stuck claims explainable, but only ``application_outcome`` authorizes
cursor completion.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0222_maintenance_claim_reconciliation"
down_revision = "0221_merge_recovery_maintenance"
branch_labels = None
depends_on = None
backward_compatible = False

_ATTEMPT_CALL_INDEX = "provider_attempt_transitions_call_id_idx"


def _drop_invalid_index(index_name: str) -> None:
    """Clear a failed concurrent build so a retried migration can rebuild it."""
    is_valid = op.get_bind().scalar(
        sa.text(
            "SELECT idx.indisvalid FROM pg_index AS idx "
            "JOIN pg_class AS relation ON relation.oid = idx.indexrelid "
            "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
            "WHERE namespace.nspname = current_schema() AND relation.relname = :index_name"
        ),
        {"index_name": index_name},
    )
    if is_valid is not None and not bool(is_valid):
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}"))


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        ALTER TABLE conversation_maintenance_progress
            ADD COLUMN IF NOT EXISTS failure_streak INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS retry_not_before TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS reconcile_attempts INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS application_outcome TEXT;
    """)
    op.execute("""
        DO $ddl$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'conversation_maintenance_progress'::regclass
                  AND conname = 'maintenance_retry_counter_check'
            ) THEN
                ALTER TABLE conversation_maintenance_progress
                ADD CONSTRAINT maintenance_retry_counter_check
                CHECK (failure_streak >= 0 AND reconcile_attempts >= 0);
            END IF;
        END;
        $ddl$
    """)
    op.execute("""
        DO $ddl$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'conversation_maintenance_progress'::regclass
                  AND conname = 'maintenance_application_claim_check'
            ) THEN
                ALTER TABLE conversation_maintenance_progress
                ADD CONSTRAINT maintenance_application_claim_check
                CHECK (application_outcome IS NULL OR claim_token IS NOT NULL);
            END IF;
        END;
        $ddl$
    """)
    # Least-observed parked claims first, then oldest park time. A claim that no
    # recorded evidence can ever resolve accumulates ``reconcile_attempts`` and
    # therefore sorts last, so a bounded pass always reaches newly parked claims
    # instead of re-reading the same permanently unresolvable ones forever.
    # ``updated_at`` stays untouched by an observation, so it remains honest
    # operator-facing evidence of when the claim was parked.
    op.execute("""
        CREATE INDEX IF NOT EXISTS maintenance_parked_claim_idx
            ON conversation_maintenance_progress (reconcile_attempts, updated_at, conversation_id, operation)
            WHERE claim_token IS NOT NULL;
    """)
    # Suspended operations are counted on every reconciliation pass, including
    # the pass that finds nothing parked, over a table with two rows per enrolled
    # conversation. ``failure_streak > 0`` is rare, so this partial index keeps
    # that count off the whole table. The predicate deliberately omits
    # ``MAX_NO_PROGRESS_STREAK``: that is application policy and may change.
    op.execute("""
        CREATE INDEX IF NOT EXISTS maintenance_failure_streak_idx
            ON conversation_maintenance_progress (failure_streak)
            WHERE failure_streak > 0;
    """)
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")
    # Entering autocommit commits the additive DDL above; the concurrent build
    # is retry-safe on its own because a failed build is dropped first.
    with op.get_context().autocommit_block():
        _drop_invalid_index(_ATTEMPT_CALL_INDEX)
        op.execute(
            sa.text(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_ATTEMPT_CALL_INDEX} "
                "ON provider_attempt_transitions ((payload->>'call_id')) "
                "WHERE payload->>'call_id' IS NOT NULL"
            )
        )


def downgrade() -> None:
    # Dropping the retry bounds would let a repeatedly failing operation spend
    # on every event again, so only the derived lookup indexes are reversible.
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_ATTEMPT_CALL_INDEX}"))
    op.execute("DROP INDEX IF EXISTS maintenance_parked_claim_idx")
    op.execute("DROP INDEX IF EXISTS maintenance_failure_streak_idx")
