"""Rename scheduled_wakeups.wake_reason to note.

Revision ID: 0008_sched_wakeup_note
Revises: 0007_scheduled_wakeups
Create Date: 2026-02-25
"""

from alembic import op
import sqlalchemy as sa

revision = "0008_sched_wakeup_note"
down_revision = "0007_scheduled_wakeups"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_name = 'scheduled_wakeups'
                      AND column_name = 'wake_reason'
                ) AND NOT EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_name = 'scheduled_wakeups'
                      AND column_name = 'note'
                ) THEN
                    ALTER TABLE scheduled_wakeups RENAME COLUMN wake_reason TO note;
                END IF;
            END $$;
            """
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_name = 'scheduled_wakeups'
                      AND column_name = 'note'
                ) AND NOT EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_name = 'scheduled_wakeups'
                      AND column_name = 'wake_reason'
                ) THEN
                    ALTER TABLE scheduled_wakeups RENAME COLUMN note TO wake_reason;
                END IF;
            END $$;
            """
        )
    )
