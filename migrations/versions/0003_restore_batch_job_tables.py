"""Restore batch job tables required for async/background execution.

Revision ID: 0003_restore_batch_job_tables
Revises: 0002_kb_embedding_dimension
Create Date: 2026-02-15
"""

from alembic import op
import sqlalchemy as sa

revision = "0003_restore_batch_job_tables"
down_revision = "0002_kb_embedding_dimension"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # Required by framework.batch.job_store for async/background tasks.
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS batch_jobs (
                job_id VARCHAR(255) PRIMARY KEY,
                created_by_user_id VARCHAR(255) NULL,
                status VARCHAR(50) NOT NULL,
                total_items INTEGER NOT NULL DEFAULT 0,
                processed_items INTEGER NOT NULL DEFAULT 0,
                metadata JSONB NULL,
                error TEXT NULL,
                created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
                started_at TIMESTAMP WITHOUT TIME ZONE NULL,
                completed_at TIMESTAMP WITHOUT TIME ZONE NULL
            )
            """
        )
    )

    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS batch_job_items (
                job_id VARCHAR(255) NOT NULL,
                item_index INTEGER NOT NULL,
                item_data JSONB NULL,
                status VARCHAR(50) NOT NULL DEFAULT 'pending',
                result JSONB NULL,
                error TEXT NULL,
                processed_at TIMESTAMP WITHOUT TIME ZONE NULL,
                PRIMARY KEY (job_id, item_index),
                CONSTRAINT fk_batch_job_items_job
                    FOREIGN KEY (job_id)
                    REFERENCES batch_jobs(job_id)
                    ON DELETE CASCADE
            )
            """
        )
    )

    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_batch_jobs_status ON batch_jobs(status)"))
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_batch_jobs_created_at ON batch_jobs(created_at)"))
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_batch_job_items_job_status ON batch_job_items(job_id, status)"))


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS batch_job_items"))
    op.execute(sa.text("DROP TABLE IF EXISTS batch_jobs"))
