"""Independent durable maintenance progress; historical enrollment is explicit."""

from alembic import op

revision = "0220_maintenance_progress"
down_revision = "0219_usage_attempt_link"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        CREATE TABLE conversation_maintenance_epoch (
            singleton BOOLEAN PRIMARY KEY DEFAULT true CONSTRAINT maintenance_epoch_singleton_check CHECK (singleton),
            eligible_since TIMESTAMP NOT NULL DEFAULT (clock_timestamp() AT TIME ZONE 'UTC')
        );
        INSERT INTO conversation_maintenance_epoch (singleton) VALUES (true);
        CREATE TABLE conversation_maintenance_progress (
            conversation_id VARCHAR(255) NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            operation TEXT NOT NULL CONSTRAINT maintenance_operation_check CHECK (operation IN ('memory', 'wiki')),
            structural_version BIGINT NOT NULL,
            completed_seq BIGINT NOT NULL DEFAULT -1
                CONSTRAINT maintenance_completed_seq_check CHECK (completed_seq >= -1),
            claim_token UUID,
            claimed_through_seq BIGINT,
            review_digest VARCHAR(64),
            last_outcome TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (conversation_id, operation),
            CONSTRAINT maintenance_claim_pair_check CHECK ((claim_token IS NULL) = (claimed_through_seq IS NULL)),
            CONSTRAINT maintenance_claim_range_check
                CHECK (claimed_through_seq IS NULL OR claimed_through_seq > completed_seq)
        );
    """)


def downgrade() -> None:
    raise RuntimeError("Maintenance completion records are forward-only; dropping them can replay paid work.")
