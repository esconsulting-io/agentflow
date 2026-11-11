"""Use timestamptz for batch job timestamps.

Revision ID: 0004_batch_job_timestamptz
Revises: 0003_restore_batch_job_tables
Create Date: 2026-02-15
"""

from alembic import op
import sqlalchemy as sa

revision = "0004_batch_job_timestamptz"
down_revision = "0003_restore_batch_job_tables"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            ALTER TABLE batch_jobs
            ALTER COLUMN created_at TYPE TIMESTAMP WITH TIME ZONE
            USING created_at AT TIME ZONE 'UTC'
            """
        )
    )
    op.execute(
        sa.text(
            """
            ALTER TABLE batch_jobs
            ALTER COLUMN started_at TYPE TIMESTAMP WITH TIME ZONE
            USING started_at AT TIME ZONE 'UTC'
            """
        )
    )
    op.execute(
        sa.text(
            """
            ALTER TABLE batch_jobs
            ALTER COLUMN completed_at TYPE TIMESTAMP WITH TIME ZONE
            USING completed_at AT TIME ZONE 'UTC'
            """
        )
    )
    op.execute(
        sa.text(
            """
            ALTER TABLE batch_job_items
            ALTER COLUMN processed_at TYPE TIMESTAMP WITH TIME ZONE
            USING processed_at AT TIME ZONE 'UTC'
            """
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            ALTER TABLE batch_job_items
            ALTER COLUMN processed_at TYPE TIMESTAMP WITHOUT TIME ZONE
            USING processed_at AT TIME ZONE 'UTC'
            """
        )
    )
    op.execute(
        sa.text(
            """
            ALTER TABLE batch_jobs
            ALTER COLUMN completed_at TYPE TIMESTAMP WITHOUT TIME ZONE
            USING completed_at AT TIME ZONE 'UTC'
            """
        )
    )
    op.execute(
        sa.text(
            """
            ALTER TABLE batch_jobs
            ALTER COLUMN started_at TYPE TIMESTAMP WITHOUT TIME ZONE
            USING started_at AT TIME ZONE 'UTC'
            """
        )
    )
    op.execute(
        sa.text(
            """
            ALTER TABLE batch_jobs
            ALTER COLUMN created_at TYPE TIMESTAMP WITHOUT TIME ZONE
            USING created_at AT TIME ZONE 'UTC'
            """
        )
    )
