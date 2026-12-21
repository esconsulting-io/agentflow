"""Create scheduled_wakeups table for durable sleep/wake.

Revision ID: 0007_scheduled_wakeups
Revises: 0006_agents_name_ci_unique
Create Date: 2026-02-25
"""

from alembic import op
import sqlalchemy as sa

revision = "0007_scheduled_wakeups"
down_revision = "0006_agents_name_ci_unique"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS scheduled_wakeups (
                wakeup_id VARCHAR(255) PRIMARY KEY,
                conversation_id VARCHAR(255) NOT NULL,
                tool_call_id VARCHAR(255) NOT NULL,
                wake_reason TEXT NOT NULL,
                scheduled_seconds INTEGER NOT NULL,
                run_at TIMESTAMP WITH TIME ZONE NOT NULL,
                status VARCHAR(50) NOT NULL DEFAULT 'scheduled',
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 5,
                claimed_at TIMESTAMP WITH TIME ZONE NULL,
                completed_at TIMESTAMP WITH TIME ZONE NULL,
                last_error TEXT NULL,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                CONSTRAINT fk_scheduled_wakeups_conversation
                    FOREIGN KEY (conversation_id)
                    REFERENCES conversations(conversation_id)
                    ON DELETE CASCADE,
                CONSTRAINT check_scheduled_wakeups_status
                    CHECK (status IN ('scheduled', 'processing', 'completed', 'failed', 'cancelled')),
                CONSTRAINT check_scheduled_wakeups_scheduled_seconds_positive
                    CHECK (scheduled_seconds >= 1),
                CONSTRAINT check_scheduled_wakeups_attempts_non_negative
                    CHECK (attempts >= 0),
                CONSTRAINT check_scheduled_wakeups_max_attempts_positive
                    CHECK (max_attempts >= 1)
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS idx_scheduled_wakeups_due
            ON scheduled_wakeups(status, run_at)
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS idx_scheduled_wakeups_processing_claimed
            ON scheduled_wakeups(status, claimed_at)
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS idx_scheduled_wakeups_conversation
            ON scheduled_wakeups(conversation_id)
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS scheduled_wakeups"))
