"""Audit conservative recovery holds without rewriting provider outcomes.

Revision ID: 0256_legacy_attempt_hold
Revises: 0255_kb_source_replacement
"""

from alembic import op

revision = "0256_legacy_attempt_hold"
down_revision = "0255_kb_source_replacement"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    # Downgrade retains financial receipts; a subsequent upgrade keeps them too.
    op.execute("ALTER TABLE funder_attempt_bindings ADD COLUMN IF NOT EXISTS recovery_evidence JSONB")
    op.execute("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'funder_attempt_bindings'::regclass
                    AND conname = 'funder_bindings_recovery_evidence'
            ) THEN
                ALTER TABLE funder_attempt_bindings ADD CONSTRAINT funder_bindings_recovery_evidence
                CHECK (recovery_evidence IS NULL OR jsonb_typeof(recovery_evidence) = 'object');
            END IF;
        END $$
    """)


def downgrade() -> None:
    # The existing binding immutability trigger protects this financial audit too.
    # Application rollback retains the nullable additive column and its receipts.
    pass
