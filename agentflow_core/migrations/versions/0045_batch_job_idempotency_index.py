"""Add unique idempotency index for batch jobs.

Revision ID: 0045_batch_job_idempotency_index
Revises: 0044_byo_llm_policy
Create Date: 2026-04-29
"""

from alembic import op
import sqlalchemy as sa

revision = "0045_batch_job_idempotency_index"
down_revision = "0044_byo_llm_policy"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_batch_jobs_idempotency_key
            ON batch_jobs (
                COALESCE(created_by_user_id, ''),
                COALESCE(metadata->>'tenant_id', ''),
                (metadata->>'idempotency_key')
            )
            WHERE metadata->>'idempotency_key' IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS idx_batch_jobs_idempotency_key"))
